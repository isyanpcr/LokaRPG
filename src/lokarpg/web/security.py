"""Localhost security guards, tiered credential storage, log redaction, and safe zip extraction."""

from __future__ import annotations

import hmac
import io
import json
import logging
import os
import posixpath
import re
import secrets
import socket
import stat
import sys
import threading
import time
import traceback
import unicodedata
import zipfile
import zlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal, get_args

from fastapi import UploadFile
from fastapi.responses import JSONResponse
from pydantic import SecretStr
from starlette.datastructures import Headers, MutableHeaders, QueryParams
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from lokarpg._paths import WORKSPACE_DIR_NAMES_CF
from lokarpg.core.models import AIProviderKind, CredentialSource, CredentialStatus, MaskedKeyInfo
from lokarpg.engines.rm_json.inspector import find_child_ci, resolve_mv_layout
from lokarpg.translators.ai_client import ENV_KEY_BY_PROVIDER, sanitize_error_text

DEFAULT_WEB_HOST = "127.0.0.1"
DEFAULT_WEB_PORT = 18470
KEYRING_SERVICE_NAME = "rpgmv-id-translator"
MAX_ZIP_BYTES = 100 * 1024 * 1024
MAX_XLSX_BYTES = 25 * 1024 * 1024
MAX_RULES_YAML_BYTES = 512 * 1024
MAX_ZIP_FILES = 5000
MAX_KEYS_PER_PROVIDER = 10

_UNSET = object()
_PROVIDERS: tuple[AIProviderKind, ...] = tuple(get_args(AIProviderKind))
_SSE_EVENTS_PATH_RE = re.compile(r"^/api/jobs/[^/]+/events$")

try:
    from keyring.errors import KeyringError as _KeyringError
    from keyring.errors import PasswordDeleteError as _PasswordDeleteError
except ImportError:
    _KeyringError = OSError
    _PasswordDeleteError = OSError

_SECURITY_HEADERS: dict[str, str] = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Cache-Control": "no-store, no-cache, must-revalidate",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; font-src 'self'; "
        "img-src 'self' data:; connect-src 'self'; object-src 'none'; "
        "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    ),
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


class InputValidationError(ValueError):
    """Raised when user-supplied Web API input or configuration fails validation."""


def validate_local_mv_project_path(raw_path: str) -> Path:
    """Canonicalize and validate a local unpacked RPG Maker MV project directory."""
    if not isinstance(raw_path, str):
        raise TypeError("Project path must be a string")
    if "\x00" in raw_path:
        raise InputValidationError("Project path contains invalid null byte")
    cleaned = raw_path.strip()
    if not cleaned:
        raise InputValidationError("Project path must not be empty")
    if ".." in Path(cleaned).parts:
        raise InputValidationError("Path traversal segments ('..') are not allowed in project path")

    expanded = os.path.expanduser(cleaned)
    # Reject UNC and Windows device-namespace paths before normpath/resolve trigger SMB probes.
    for candidate in (cleaned, expanded):
        if candidate[:2].replace("\\", "/") == "//" or candidate.startswith(("\\??\\", "/??/")):
            raise InputValidationError(
                "UNC or network paths are not allowed for local project path"
            )

    normalized_str = os.path.normpath(expanded)
    try:
        resolved = Path(normalized_str).resolve(strict=True)
    except OSError as exc:
        raise InputValidationError(f"Project directory does not exist: {cleaned}") from exc
    if not resolved.is_dir():
        raise InputValidationError(f"Project path is not a directory: {resolved}")

    _, data_dir = resolve_mv_layout(resolved)
    sys_file = find_child_ci(data_dir, "System.json", want_dir=False)
    if sys_file is None or not sys_file.is_file():
        raise InputValidationError(f"RPG Maker MV/MZ System.json not found in {data_dir}")
    return resolved


def _is_reparse_or_symlink(path: Path) -> bool:
    """Return True if `path` is a symlink or Windows junction/reparse point (Py 3.11+)."""
    try:
        if path.is_symlink():
            return True
    except OSError:
        pass
    isjunction = getattr(os.path, "isjunction", None)
    if callable(isjunction):
        try:
            if isjunction(path):
                return True
        except OSError:
            pass
    try:
        st = os.lstat(path)
    except OSError:
        return False
    attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attrs & reparse_flag)


def _normalize_win_extended_path(path: Path) -> Path:
    """Strip Windows extended-length prefixes (`\\\\?\\X:\\` and `\\\\?\\UNC\\`) cleanly."""
    raw = str(path)
    if len(raw) >= 8 and raw.startswith("\\\\?\\") and raw[4:8].upper() == "UNC\\":
        return Path("\\\\" + raw[8:])
    if len(raw) >= 7 and raw.startswith("\\\\?\\") and raw[4].isalpha() and raw[5:7] == ":\\":
        return Path(raw[4:])
    return path


def assert_safe_workspace_path(
    path: Path,
    project_root: Path,
    *,
    max_bytes: int | None = None,
    label: str = "workspace path",
) -> Path:
    """Verify `path` stays inside `project_root` without traversing symlinks or junctions."""
    root_resolved = _normalize_win_extended_path(project_root.resolve())
    path_norm = _normalize_win_extended_path(path)
    project_root_norm = _normalize_win_extended_path(project_root)

    rel: Path | None = None
    for base in (project_root_norm, root_resolved):
        try:
            rel = path_norm.relative_to(base)
            break
        except ValueError:
            continue
    if (
        rel is None
        and path_norm.is_absolute()
        and ".." not in path_norm.parts
        and path_norm != path_norm.parent
    ):
        try:
            parent_resolved = _normalize_win_extended_path(path_norm.parent.resolve())
        except OSError:
            parent_resolved = None
        if parent_resolved is not None and parent_resolved.is_relative_to(root_resolved):
            rel = parent_resolved.relative_to(root_resolved) / path_norm.name

    cur = root_resolved
    if rel is None:
        raise InputValidationError(f"{label} escapes project directory: {path}")
    for part in rel.parts:
        if part in ("", "."):
            continue
        if part == "..":
            if cur == root_resolved:
                raise InputValidationError(f"{label} escapes project directory: {path}")
            cur = cur.parent
            continue
        cur = cur / part
        if _is_reparse_or_symlink(cur):
            raise InputValidationError(f"{label} traverses symlink or junction: {cur}")

    try:
        resolved = _normalize_win_extended_path(cur.resolve())
    except OSError:
        if _is_reparse_or_symlink(cur):
            raise InputValidationError(f"{label} traverses symlink or junction: {cur}") from None
        resolved = cur

    if not resolved.is_relative_to(root_resolved):
        if _is_reparse_or_symlink(cur):
            raise InputValidationError(f"{label} traverses symlink or junction: {cur}")
        if cur != root_resolved:
            try:
                parent_resolved = _normalize_win_extended_path(cur.parent.resolve())
            except OSError:
                parent_resolved = None
            if (
                parent_resolved is not None
                and parent_resolved.is_relative_to(root_resolved)
                and not _is_reparse_or_symlink(cur.parent)
                and not _is_reparse_or_symlink(cur)
            ):
                resolved = parent_resolved / cur.name
        if not resolved.is_relative_to(root_resolved):
            raise InputValidationError(f"{label} escapes project directory: {path}")

    if max_bytes is not None and resolved.exists():
        if _is_reparse_or_symlink(resolved):
            raise InputValidationError(f"{label} traverses symlink or junction: {resolved}")
        st = os.lstat(resolved)
        if stat.S_ISREG(st.st_mode) and st.st_size > max_bytes:
            raise InputValidationError(f"{label} exceeds maximum size ({max_bytes} bytes): {path}")
    return resolved


def read_bounded_workspace_text(
    path: Path,
    project_root: Path,
    *,
    max_bytes: int = MAX_RULES_YAML_BYTES,
    encoding: str = "utf-8",
    label: str = "workspace file",
) -> str:
    """Safely read a UTF-8 text file inside `project_root` with strict symlink & size caps."""
    resolved = assert_safe_workspace_path(
        path,
        project_root,
        max_bytes=max_bytes,
        label=label,
    )
    with resolved.open("rb") as handle:
        raw = handle.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise InputValidationError(f"{label} exceeds maximum size ({max_bytes} bytes): {path}")
    return raw.decode(encoding)


class UnsafeArchiveError(ValueError):
    """Raised when an uploaded archive violates path traversal, symlink, or size rules."""


def find_available_port(
    host: str = DEFAULT_WEB_HOST,
    preferred: int = DEFAULT_WEB_PORT,
    *,
    max_attempts: int = 20,
) -> int:
    """Bind `preferred` (scanning sequentially up to `max_attempts`), else an ephemeral port."""
    if not (0 <= preferred <= 65535):
        raise ValueError(f"Port must be between 0 and 65535, got {preferred}")
    if max_attempts < 1:
        raise ValueError(f"max_attempts must be >= 1, got {max_attempts}")
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    if preferred > 0:
        for offset in range(max_attempts):
            candidate = preferred + offset
            if candidate > 65535:
                break
            with socket.socket(family, socket.SOCK_STREAM) as sock:
                try:
                    sock.bind((host, candidate))
                    return int(sock.getsockname()[1])
                except OSError:
                    continue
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


@dataclass(frozen=True)
class _StoredKeyEntry:
    id: str
    secret: SecretStr
    label: str = ""


def _mask_api_key(raw_key: str) -> str:
    cleaned = raw_key.strip()
    if len(cleaned) <= 8:
        return "*" * max(4, len(cleaned))
    return f"{cleaned[:4]}...{cleaned[-4:]}"


def _legacy_key_id(provider: str, index: int | None = None) -> str:
    base = f"kr-legacy-{provider}"
    return base if index is None or index == 0 else f"{base}-{index}"


class CredentialStore:
    """Tiered API key store: in-memory session -> OS keyring -> environment variables."""

    def __init__(
        self,
        *,
        keyring_backend: Any = _UNSET,
        environ: Mapping[str, str] | None = None,
        keyring_cache_ttl: float = 60.0,
        keyring_retry_cooldown: float = 30.0,
    ) -> None:
        self._lock = threading.RLock()
        self._keyring_io_lock = threading.Lock()
        self._session: dict[str, list[_StoredKeyEntry]] = {}
        self._known_secrets: set[str] = set()
        self._keyring_cache: dict[AIProviderKind, tuple[float, tuple[_StoredKeyEntry, ...]]] = {}
        self._keyring_cache_gen: dict[AIProviderKind, int] = {}
        self._keyring_cache_ttl = max(0.0, float(keyring_cache_ttl))
        self._keyring_retry_cooldown = max(0.0, float(keyring_retry_cooldown))
        self._keyring_broken_until: float = 0.0
        self._environ: Mapping[str, str] = os.environ if environ is None else environ
        self._keyring = _load_default_keyring() if keyring_backend is _UNSET else keyring_backend
        self._keyring_broken = self._keyring is None
        for p in _PROVIDERS:
            for env_k in self._read_env_list(p):
                self._known_secrets.add(env_k.get_secret_value())

    def _invalidate_keyring_cache(self, provider: AIProviderKind | None = None) -> None:
        with self._lock:
            if provider is None:
                for key in list(self._keyring_cache_gen) + list(self._keyring_cache):
                    self._keyring_cache_gen[key] = self._keyring_cache_gen.get(key, 0) + 1
                self._keyring_cache.clear()
                return
            self._keyring_cache.pop(provider, None)
            self._keyring_cache_gen[provider] = self._keyring_cache_gen.get(provider, 0) + 1

    @property
    def keyring_available(self) -> bool:
        """Return True when a functional OS keyring backend is configured."""
        with self._lock:
            if self._keyring is None:
                return False
            return not (self._keyring_broken and time.monotonic() < self._keyring_broken_until)

    def _mark_keyring_broken(self) -> None:
        with self._lock:
            self._keyring_broken = True
            self._keyring_broken_until = time.monotonic() + self._keyring_retry_cooldown
            self._invalidate_keyring_cache(None)

    def _parse_keyring_payload(
        self,
        raw: str,
        *,
        provider: AIProviderKind,
    ) -> list[_StoredKeyEntry]:
        cleaned = raw.strip()
        if not cleaned:
            return []
        if cleaned.startswith("{"):
            try:
                data = json.loads(cleaned)
            except ValueError:
                data = None
            if isinstance(data, dict) and isinstance(data.get("keys"), list):
                parsed: list[_StoredKeyEntry] = []
                new_secrets: list[str] = []
                for idx, item in enumerate(data["keys"]):
                    if not isinstance(item, dict):
                        continue
                    key_val = item.get("key")
                    if not isinstance(key_val, str) or not key_val.strip():
                        continue
                    k_clean = key_val.strip()
                    kid = item.get("id")
                    k_id = (
                        kid.strip()
                        if isinstance(kid, str) and kid.strip()
                        else _legacy_key_id(provider, idx)
                    )
                    lbl = item.get("label")
                    k_lbl = lbl.strip() if isinstance(lbl, str) else ""
                    new_secrets.append(k_clean)
                    parsed.append(_StoredKeyEntry(id=k_id, secret=SecretStr(k_clean), label=k_lbl))
                if new_secrets:
                    with self._lock:
                        self._known_secrets.update(new_secrets)
                return parsed
        with self._lock:
            self._known_secrets.add(cleaned)
        return [
            _StoredKeyEntry(
                id=_legacy_key_id(provider),
                secret=SecretStr(cleaned),
                label="",
            )
        ]

    def _read_keyring_entries(self, provider: AIProviderKind) -> list[_StoredKeyEntry]:
        if provider == "ollama":
            return []
        with self._lock:
            if not self.keyring_available:
                return []
            cached = self._keyring_cache.get(provider)
            if cached is not None:
                expires_at, entries = cached
                if time.monotonic() < expires_at:
                    return list(entries)
                self._keyring_cache.pop(provider, None)
            gen = self._keyring_cache_gen.get(provider, 0)
            backend = self._keyring
        try:
            raw = backend.get_password(KEYRING_SERVICE_NAME, provider)
        except (_KeyringError, OSError, RuntimeError, ValueError):
            self._mark_keyring_broken()
            return []
        with self._lock:
            if self._keyring_broken:
                self._keyring_broken = False
                self._keyring_broken_until = 0.0
            parsed = (
                self._parse_keyring_payload(raw, provider=provider)
                if isinstance(raw, str) and raw.strip()
                else []
            )
            # Guard against caching stale reads if a mutation invalidated this provider mid-IPC.
            if (
                self._keyring_cache_ttl > 0
                and self._keyring_cache_gen.get(provider, 0) == gen
                and self.keyring_available
            ):
                self._keyring_cache[provider] = (
                    time.monotonic() + self._keyring_cache_ttl,
                    tuple(parsed),
                )
            return parsed

    def _write_keyring_entries(
        self,
        provider: AIProviderKind,
        entries: list[_StoredKeyEntry],
    ) -> bool:
        if not self.keyring_available or provider == "ollama":
            return False
        if not entries:
            try:
                self._keyring.delete_password(KEYRING_SERVICE_NAME, provider)
            except _PasswordDeleteError:
                pass
            except (_KeyringError, OSError, RuntimeError, ValueError):
                self._mark_keyring_broken()
                return False
            finally:
                self._invalidate_keyring_cache(provider)
            return True
        if len(entries) == 1 and not entries[0].label:
            payload = entries[0].secret.get_secret_value()
        else:
            payload = json.dumps(
                {
                    "v": 1,
                    "keys": [
                        {
                            "id": e.id,
                            "key": e.secret.get_secret_value(),
                            "label": e.label,
                        }
                        for e in entries
                    ],
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
        try:
            self._keyring.set_password(KEYRING_SERVICE_NAME, provider, payload)
            with self._lock:
                if self._keyring_broken:
                    self._keyring_broken = False
                    self._keyring_broken_until = 0.0
            self._invalidate_keyring_cache(provider)
            return True
        except (_KeyringError, OSError, RuntimeError, ValueError):
            self._mark_keyring_broken()
            return False

    def _read_keyring(self, provider: AIProviderKind) -> SecretStr | None:
        entries = self._read_keyring_entries(provider)
        return entries[0].secret if entries else None

    def _read_env_list(self, provider: AIProviderKind) -> list[SecretStr]:
        out: list[SecretStr] = []
        seen: set[str] = set()
        for env_name in ENV_KEY_BY_PROVIDER.get(provider, ()):
            raw = self._environ.get(env_name, "").strip()
            if not raw:
                continue
            for part in raw.split(","):
                cleaned = part.strip()
                if cleaned and cleaned not in seen:
                    seen.add(cleaned)
                    out.append(SecretStr(cleaned))
        return out

    def _read_env(self, provider: AIProviderKind) -> SecretStr | None:
        items = self._read_env_list(provider)
        return items[0] if items else None

    @staticmethod
    def _normalize_persist(
        persist: Literal["session", "keyring"] | bool,
    ) -> Literal["session", "keyring"]:
        if isinstance(persist, bool):
            return "keyring" if persist else "session"
        return persist

    def set_key(
        self,
        provider: AIProviderKind,
        api_key: str,
        *,
        persist: Literal["session", "keyring"] | bool = "session",
    ) -> Literal["session", "keyring"]:
        """Store a single primary API key in session memory or OS keyring."""
        if provider == "ollama":
            raise InputValidationError("Ollama runs locally and does not use API keys")
        cleaned = api_key.strip()
        if not cleaned:
            raise InputValidationError("API key must not be empty")
        mode = self._normalize_persist(persist)
        entry = _StoredKeyEntry(id=f"k-{secrets.token_hex(4)}", secret=SecretStr(cleaned))
        with self._lock:
            self._known_secrets.add(cleaned)
        if mode == "keyring":
            with self._keyring_io_lock:
                wrote = self._write_keyring_entries(provider, [entry])
            if wrote:
                with self._lock:
                    self._session.pop(provider, None)
                return "keyring"
        with self._lock:
            self._session[provider] = [entry]
        return "session"

    def add_key(
        self,
        provider: AIProviderKind,
        api_key: str,
        *,
        persist: Literal["session", "keyring"] | bool = True,
        label: str | None = None,
    ) -> MaskedKeyInfo:
        """Append an API key to a provider's pool (capped at 10 keys)."""
        if provider == "ollama":
            raise InputValidationError("Ollama runs locally and does not use API keys")
        cleaned = api_key.strip()
        if not cleaned:
            raise InputValidationError("API key must not be empty")
        clean_label = (label or "").strip()[:48]
        mode = self._normalize_persist(persist)
        with self._lock:
            self._known_secrets.add(cleaned)
        # Serialize OS keyring read-modify-write outside _lock so readers never stall.
        with self._keyring_io_lock:
            kr_entries = self._read_keyring_entries(provider)
            with self._lock:
                sess_entries = list(self._session.get(provider, ()))
                for src_name, pool in (("session", sess_entries), ("keyring", kr_entries)):
                    for existing in pool:
                        if existing.secret.get_secret_value() == cleaned:
                            return MaskedKeyInfo(
                                id=existing.id,
                                masked_preview=_mask_api_key(cleaned),
                                source=src_name,  # type: ignore[arg-type]
                                label=existing.label or clean_label,
                            )
                total_stored = len(sess_entries) + len(kr_entries)
                if total_stored >= MAX_KEYS_PER_PROVIDER:
                    raise InputValidationError(
                        f"Maksimal {MAX_KEYS_PER_PROVIDER} API key per provider ({provider})."
                    )
                new_entry = _StoredKeyEntry(
                    id=f"k-{secrets.token_hex(4)}",
                    secret=SecretStr(cleaned),
                    label=clean_label,
                )
                try_keyring = mode == "keyring" and self.keyring_available
            if try_keyring and self._write_keyring_entries(provider, [*kr_entries, new_entry]):
                return MaskedKeyInfo(
                    id=new_entry.id,
                    masked_preview=_mask_api_key(cleaned),
                    source="keyring",
                    label=clean_label,
                )
            with self._lock:
                sess_entries = list(self._session.get(provider, ()))
                sess_entries.append(new_entry)
                self._session[provider] = sess_entries
            return MaskedKeyInfo(
                id=new_entry.id,
                masked_preview=_mask_api_key(cleaned),
                source="session",
                label=clean_label,
            )

    def remove_key(self, provider: AIProviderKind, key_id: str) -> None:
        """Remove a single key from session or OS keyring pool by `key_id`."""
        target_id = key_id.strip()
        if not target_id:
            raise InputValidationError("key_id must not be empty")
        with self._lock:
            sess_entries = list(self._session.get(provider, ()))
            new_sess = [e for e in sess_entries if e.id != target_id]
            if len(new_sess) != len(sess_entries):
                if new_sess:
                    self._session[provider] = new_sess
                else:
                    self._session.pop(provider, None)
                return
        # Serialize OS keyring read-modify-write outside _lock so readers never stall.
        with self._keyring_io_lock:
            kr_entries = self._read_keyring_entries(provider)
            new_kr = [e for e in kr_entries if e.id != target_id]
            if len(new_kr) != len(kr_entries):
                self._write_keyring_entries(provider, new_kr)
                return
        raise InputValidationError(f"Unknown key_id {key_id!r} for provider {provider!r}")

    def _collect_entries(
        self,
        provider: AIProviderKind,
    ) -> list[tuple[CredentialSource, _StoredKeyEntry]]:
        if provider == "ollama":
            return []
        with self._lock:
            sess_entries = list(self._session.get(provider, ()))
        # Keep keyring IPC outside _lock so iter_active_secrets() never blocks.
        kr_entries = self._read_keyring_entries(provider)
        env_secrets = self._read_env_list(provider)
        if env_secrets:
            with self._lock:
                for s in env_secrets:
                    self._known_secrets.add(s.get_secret_value())

        combined: list[tuple[CredentialSource, _StoredKeyEntry]] = []
        seen_vals: set[str] = set()
        for src_name, entries in (("session", sess_entries), ("keyring", kr_entries)):
            for entry in entries:
                val = entry.secret.get_secret_value()
                if val in seen_vals:
                    continue
                seen_vals.add(val)
                combined.append((src_name, entry))
        for idx, env_secret in enumerate(env_secrets):
            val = env_secret.get_secret_value()
            if val in seen_vals:
                continue
            seen_vals.add(val)
            combined.append(("env", _StoredKeyEntry(id=f"env-{idx}", secret=env_secret)))
        return combined

    def get_keys(self, provider: AIProviderKind) -> list[SecretStr]:
        """Return deduplicated API keys for `provider` (session -> keyring -> env)."""
        return [entry.secret for _, entry in self._collect_entries(provider)]

    def get_key_by_id(self, provider: AIProviderKind, key_id: str) -> SecretStr | None:
        """Resolve a single SecretStr by its non-secret `key_id`."""
        target_id = key_id.strip()
        for _, entry in self._collect_entries(provider):
            if entry.id == target_id:
                return entry.secret
        return None

    def get_key(self, provider: AIProviderKind) -> SecretStr | None:
        """Resolve primary provider key with precedence: session -> keyring -> env."""
        keys = self.get_keys(provider)
        return keys[0] if keys else None

    def delete_key(self, provider: AIProviderKind) -> None:
        """Remove all provider credentials from session memory and OS keyring."""
        with self._lock:
            self._session.pop(provider, None)
            self._invalidate_keyring_cache(provider)
            can_delete = self.keyring_available
            backend = self._keyring
        if can_delete:
            with self._keyring_io_lock:
                try:
                    backend.delete_password(KEYRING_SERVICE_NAME, provider)
                except _PasswordDeleteError:
                    pass
                except (_KeyringError, OSError, RuntimeError, ValueError):
                    self._mark_keyring_broken()
                finally:
                    self._invalidate_keyring_cache(provider)

    def delete_password(self, provider: AIProviderKind) -> None:
        """Alias for `delete_key` matching the keyring `delete_password` contract."""
        self.delete_key(provider)

    def get_status(self, provider: AIProviderKind) -> CredentialStatus:
        """Return non-secret credential availability, key count, and masked previews."""
        entries = self._collect_entries(provider)
        source: CredentialSource = entries[0][0] if entries else "none"
        masked = [
            MaskedKeyInfo(
                id=entry.id,
                masked_preview=_mask_api_key(entry.secret.get_secret_value()),
                source=src,
                label=entry.label,
            )
            for src, entry in entries
        ]
        return CredentialStatus(
            provider=provider,
            configured=bool(entries),
            source=source,
            keyring_available=self.keyring_available,
            key_count=len(masked),
            masked_keys=masked,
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
        extra = self._secret_getter() if self._secret_getter is not None else None
        return sanitize_error_text(text, extra_secrets=extra)

    def _scrub_record_extras(self, record: logging.LogRecord) -> None:
        if isinstance(record.exc_text, str):
            record.exc_text = self._scrub_text(record.exc_text)
        if isinstance(record.stack_info, str):
            record.stack_info = self._scrub_text(record.stack_info)
        if record.exc_info:
            exc_tuple: tuple[Any, Any, Any] | None = None
            if isinstance(record.exc_info, tuple) and len(record.exc_info) == 3:
                exc_tuple = record.exc_info
            elif isinstance(record.exc_info, BaseException):
                exc_tuple = (type(record.exc_info), record.exc_info, record.exc_info.__traceback__)
            elif record.exc_info is True:
                info = sys.exc_info()
                if info[0] is not None:
                    exc_tuple = info
            if exc_tuple is not None and exc_tuple[0] is not None:
                exc_text = "".join(traceback.format_exception(*exc_tuple)).rstrip("\n")
                scrubbed_exc = self._scrub_text(exc_text)
                if scrubbed_exc != exc_text:
                    # Drop raw exc_info so formatters render only the redacted exc_text.
                    record.exc_text = scrubbed_exc
                    record.exc_info = None

    def filter(self, record: logging.LogRecord) -> bool:
        """Redact secrets while keeping `uvicorn.access` tuple args intact for AccessFormatter."""
        if record.name == "uvicorn.access" and isinstance(record.args, tuple):
            if isinstance(record.msg, str):
                record.msg = self._scrub_text(record.msg)
            record.args = tuple(
                self._scrub_text(arg) if isinstance(arg, str) else arg for arg in record.args
            )
            color_message = record.__dict__.get("color_message")
            if isinstance(color_message, str):
                record.__dict__["color_message"] = self._scrub_text(color_message)
            self._scrub_record_extras(record)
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
        self._scrub_record_extras(record)
        return True


_WINDOWS_RESERVED_NAMES: frozenset[str] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        "CONIN$",
        "CONOUT$",
        *(f"COM{i}" for i in range(10)),
        *(f"LPT{i}" for i in range(10)),
    }
)


def _validate_zip_member_path(raw_name: str) -> PurePosixPath | None:
    if not raw_name:
        return None
    if "\x00" in raw_name:
        raise UnsafeArchiveError(f"Null byte not allowed in archive path: {raw_name!r}")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_name):
        raise UnsafeArchiveError(f"Control character not allowed in archive path: {raw_name!r}")
    if "\\" in raw_name or raw_name.startswith("/"):
        raise UnsafeArchiveError(f"Unsafe absolute or backslash path in archive: {raw_name!r}")
    if ":" in raw_name:
        raise UnsafeArchiveError(f"Colon or drive/ADS path not allowed in archive: {raw_name!r}")
    if any(ch in raw_name for ch in '<>"|?*'):
        raise UnsafeArchiveError(
            f"Windows illegal filename character not allowed in archive: {raw_name!r}"
        )
    posix = PurePosixPath(raw_name)
    if not posix.parts or any(part in ("..", ".", "") for part in posix.parts):
        raise UnsafeArchiveError(f"Unsafe directory or traversal path in archive: {raw_name!r}")
    for part in posix.parts:
        part_cf = part.casefold()
        if part_cf in WORKSPACE_DIR_NAMES_CF:
            raise UnsafeArchiveError(
                f"Internal workspace directory {part_cf!r} not allowed in archive: {raw_name!r}"
            )
        if part.rstrip(" .") != part:
            raise UnsafeArchiveError(
                f"Trailing space or dot not allowed in archive path: {raw_name!r}"
            )
        stem = unicodedata.normalize("NFKC", part.split(".", 1)[0].rstrip(" ")).upper()
        if stem in _WINDOWS_RESERVED_NAMES:
            raise UnsafeArchiveError(
                f"Windows reserved device name not allowed in archive: {raw_name!r}"
            )
    if raw_name.endswith("/"):
        return None
    return posix


class UploadTooLargeError(ValueError):
    """Raised when an uploaded stream or payload exceeds the configured byte cap."""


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
            raise UploadTooLargeError(f"{label} exceeds max allowed size ({max_bytes} bytes)")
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
    dest_resolved = _normalize_win_extended_path(dest_dir.resolve())
    dest_resolved.mkdir(parents=True, exist_ok=True)
    source: Path | io.BytesIO = archive if isinstance(archive, Path) else io.BytesIO(archive)

    try:
        zf_cm = zipfile.ZipFile(source, "r")
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, zlib.error, EOFError) as exc:
        raise UnsafeArchiveError(f"Invalid or unsupported ZIP archive: {exc}") from exc

    # Re-open legacy Japanese ZIPs (no UTF-8 flag 0x800, non-ASCII names) with CP932 metadata.
    needs_cp932 = False
    try:
        for info in zf_cm.infolist():
            if (info.flag_bits & 0x800) == 0 and any(ord(ch) > 127 for ch in info.filename):
                needs_cp932 = True
                break
        if needs_cp932:
            zf_cm.close()
            if isinstance(source, io.BytesIO):
                source.seek(0)
            try:
                zf_cm = zipfile.ZipFile(source, "r", metadata_encoding="cp932")
            except (
                UnicodeDecodeError,
                ValueError,
                zipfile.BadZipFile,
                RuntimeError,
                NotImplementedError,
                zlib.error,
                EOFError,
            ):
                if isinstance(source, io.BytesIO):
                    source.seek(0)
                zf_cm = zipfile.ZipFile(source, "r")
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, zlib.error, EOFError) as exc:
        raise UnsafeArchiveError(f"Invalid or unsupported ZIP archive: {exc}") from exc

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
                    tuple(seg.casefold() for seg in p.parts[1:])
                    in (("www", "data", "system.json"), ("data", "system.json"))
                    for _, p in validated
                )
            ):
                validated = [(info, PurePosixPath(*p.parts[1:])) for info, p in validated]

        has_root_system_json = any(
            len(p.parts) == 1 and p.name.casefold() == "system.json" for _, p in validated
        )
        has_nested_data = any(
            len(p.parts) >= 2 and p.parts[-2].casefold() == "data" for _, p in validated
        )

        # Flat ZIPs containing raw MV/MZ JSONs (e.g. Map001.json, System.json) nest under data/.
        target_base = (
            dest_resolved / "data"
            if has_root_system_json and not has_nested_data
            else dest_resolved
        )
        created_files: list[Path] = []
        created_dirs: list[Path] = []

        def _mkdir_tracked(dir_path: Path) -> None:
            missing: list[Path] = []
            cur = dir_path
            while cur != dest_resolved and not cur.exists():
                missing.append(cur)
                if cur == cur.parent:
                    break
                cur = cur.parent
            dir_path.mkdir(parents=True, exist_ok=True)
            for new_dir in reversed(missing):
                if new_dir not in created_dirs:
                    created_dirs.append(new_dir)

        def _rollback_extracted() -> None:
            for fpath in reversed(created_files):
                try:
                    fpath.unlink(missing_ok=True)
                except OSError:
                    pass
            for dpath in reversed(created_dirs):
                try:
                    dpath.rmdir()
                except OSError:
                    pass

        running_bytes = 0
        try:
            _mkdir_tracked(target_base)
            for info, posix in validated:
                raw_out = target_base.joinpath(*posix.parts)
                cur_check = dest_resolved
                for part in raw_out.relative_to(dest_resolved).parts:
                    cur_check = cur_check / part
                    if _is_reparse_or_symlink(cur_check):
                        raise UnsafeArchiveError(
                            f"Archive member traverses symlink or junction: {info.filename!r}"
                        )
                out_path = _normalize_win_extended_path(raw_out.resolve())
                if not out_path.is_relative_to(dest_resolved):
                    raise UnsafeArchiveError(
                        f"Archive member escapes target dir: {info.filename!r}"
                    )
                _mkdir_tracked(out_path.parent)
                created_files.append(out_path)
                try:
                    with zf.open(info, "r") as src_stream, out_path.open("wb") as dst_stream:
                        while chunk := src_stream.read(65536):
                            running_bytes += len(chunk)
                            if running_bytes > max_uncompressed_bytes:
                                raise UnsafeArchiveError(
                                    f"Decompressed bytes exceed limit ({max_uncompressed_bytes})"
                                )
                            dst_stream.write(chunk)
                except UnsafeArchiveError:
                    raise
                except (
                    zipfile.BadZipFile,
                    RuntimeError,
                    NotImplementedError,
                    zlib.error,
                    EOFError,
                ) as exc:
                    raise UnsafeArchiveError(
                        f"Encrypted or unsupported ZIP entry {info.filename!r}: {exc}"
                    ) from exc
        except BaseException:
            _rollback_extracted()
            raise

    return dest_resolved


class LocalSecurityMiddleware:
    """Pure ASGI middleware enforcing localhost Origin, X-Local-Token, and security headers."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        allowed_origins: frozenset[str],
        session_token: str,
        allow_sse_query_token: bool = False,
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
        if headers.get("sec-fetch-site", "").strip().lower() == "cross-site":
            resp = JSONResponse(
                {"detail": "Forbidden Cross-Site Request"},
                status_code=403,
                headers=_SECURITY_HEADERS,
            )
            await resp(scope, receive, send)
            return
        origins = headers.getlist("origin")
        if any(origin not in self.allowed_origins for origin in origins):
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
            if not provided or not hmac.compare_digest(
                provided.encode("utf-8"),
                self.session_token.encode("utf-8"),
            ):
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
