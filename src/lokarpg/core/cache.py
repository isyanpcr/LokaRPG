"""SQLite WAL translation cache, Translation Memory, and single-writer async queue."""

from __future__ import annotations

import asyncio
import ctypes
import hashlib
import json
import os
import re
import sqlite3
import stat
import threading
import time
import urllib.parse
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Self

from pydantic import SecretStr

from lokarpg._paths import EN_ID_DATA_DIR, get_data_dir
from lokarpg.core.models import (
    CacheEntry,
    CacheSecurityError,
    JobRecord,
    UnitProgressRecord,
    UnitRepairRecord,
    UnitRepairStatus,
    canonical_json_sha256,
)

SCHEMA_USER_VERSION: int = 3
_JOB_LOCK_OFFSET: int = 0x40000000
_CORRUPT_SIDECAR_SUFFIXES: tuple[str, ...] = ("-wal", "-shm", "-journal")
_SQLITE_MAX_PARAMS = 500
_SQLITE_SNAPSHOT_CHUNK_SIZE = 499
_REPAIR_BATCH_CHUNK_SIZE = 400
_DONE_PROGRESS_STATUSES: frozenset[str] = frozenset({"translated", "quarantined", "skipped"})
_DEFAULT_POSTEDIT_RULES_PATH = EN_ID_DATA_DIR / "postedit_rules_id.yaml"
_DEFAULT_FORBIDDEN_WORDS_PATH = EN_ID_DATA_DIR / "forbidden_words_id.yaml"
_DEFAULT_SHORT_PHRASES_PATH = EN_ID_DATA_DIR / "short_phrases_id.json"

_SECRET_EXACT_KEYS: frozenset[str] = frozenset(
    {
        "api_key",
        "apikey",
        "access_key",
        "secret",
        "password",
        "passwd",
        "token",
        "auth_tokens",
        "access_tokens",
        "refresh_tokens",
        "authorization",
        "bearer",
        "credential",
        "credentials",
        "private_key",
        "cookie",
        "set_cookie",
        "x_auth_token",
    }
)
_SECRET_KEY_SUBSTRINGS: tuple[str, ...] = (
    "api_key",
    "apikey",
    "api_token",
    "auth_token",
    "access_token",
    "refresh_token",
    "bearer_token",
    "authorization",
    "bearer",
    "access_key",
    "secret",
    "password",
    "passwd",
    "private_key",
    "credential",
    "cookie",
    "set_cookie",
    "x_auth_token",
)
_SAFE_TOKEN_KEYS: frozenset[str] = frozenset(
    {
        "max_tokens",
        "max_output_tokens",
        "max_completion_tokens",
        "prompt_tokens",
        "completion_tokens",
        "token_limit",
        "token_budget",
        "tokens_per_minute",
        "tokenizer",
        "token_shield_mode",
        "tokens",
    }
)
_SECRET_VALUE_RE = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{20,}|ghp_[A-Za-z0-9]{20,}"
    r"|gho_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|gsk_[A-Za-z0-9]{20,}"
    r"|hf_[A-Za-z0-9]{20,}|pplx-[A-Za-z0-9._-]{8,}|xai-[A-Za-z0-9._-]{8,}"
    r"|nvapi-[A-Za-z0-9._-]{6,}|tvly-[A-Za-z0-9._-]{6,}"
    r"|(?:https?|socks(?:4|4a|5|5h)?)://(?:[^/\s:@]+:(?!\[REDACTED\]@)[^/\s@]+"
    r"|(?!\[REDACTED\]@)[^/\s:@]+)@"
    r"|Bearer\s+(?!\[REDACTED\](?:[\s\"'&,};]|$))(?:\[REDACTED\]|[^\s\"'&,};]){2,}"
    r"|['\"]?(?:x-goog-api-key|x-api-key|x-auth-token|x-local-token"
    r"|proxy-authorization|authorization|set-cookie|cookie"
    r"|password|passwd|api[-_]?key|apikey|client[-_]?secret"
    r"|access[-_]?token|auth[-_]?token|api[-_]?token)"
    r"['\"]?\s*[=:]\s*['\"]?(?:(?:Basic|Token|Bearer)\s+)?"
    r"(?!\[REDACTED\](?:[\s\"'&,};]|$)|(?:Basic|Token|Bearer)\s+\[REDACTED\](?:[\s\"'&,};]|$))"
    r"[^\s\"'&,};]{4,}"
    r"|(?:[?&#]|%3[Ff]|%26|%23)(?:key|x[-_]?api[-_]?key|api[-_]?key|api[-_]?token"
    r"|auth[-_]?token|client[-_]?secret|secret|password|passwd|auth|token|access[-_]?token)"
    r"(?:=|%3[Dd])(?!\[REDACTED\](?:[&#\"'\s]|%26|%23|$))[^\s&#\"']+)",
    re.IGNORECASE,
)

_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS translations (
        cache_key TEXT PRIMARY KEY,
        source_hash TEXT NOT NULL,
        context_bucket TEXT NOT NULL,
        speaker_id TEXT NOT NULL,
        mode TEXT NOT NULL,
        provider TEXT NOT NULL,
        model_id TEXT NOT NULL,
        source_text TEXT NOT NULL,
        translated_text TEXT NOT NULL,
        origin TEXT NOT NULL CHECK(origin IN ('draft_mt', 'ai_cerdas', 'human_edit')),
        qa_flags TEXT NOT NULL DEFAULT '[]',
        updated_at TEXT NOT NULL,
        source_lang TEXT NOT NULL DEFAULT 'en'
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_translations_tm
        ON translations (source_hash, context_bucket, origin, source_lang)
    """,
    # Leading origin enables SEARCH; rowid-backed index orders updated_at ties by rowid.
    """
    CREATE INDEX IF NOT EXISTS idx_translations_human_edits
        ON translations (origin, updated_at)
        WHERE origin = 'human_edit'
    """,
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS translations_fts USING fts5(
        source_text,
        translated_text,
        content='translations',
        content_rowid='rowid',
        tokenize='trigram'
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS translations_fts_ai AFTER INSERT ON translations BEGIN
        INSERT INTO translations_fts(rowid, source_text, translated_text)
        VALUES (new.rowid, new.source_text, new.translated_text);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS translations_fts_ad AFTER DELETE ON translations BEGIN
        INSERT INTO translations_fts(translations_fts, rowid, source_text, translated_text)
        VALUES ('delete', old.rowid, old.source_text, old.translated_text);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS translations_fts_au
        AFTER UPDATE OF source_text, translated_text ON translations BEGIN
        INSERT INTO translations_fts(translations_fts, rowid, source_text, translated_text)
        VALUES ('delete', old.rowid, old.source_text, old.translated_text);
        INSERT INTO translations_fts(rowid, source_text, translated_text)
        VALUES (new.rowid, new.source_text, new.translated_text);
    END
    """,
    """
    CREATE TABLE IF NOT EXISTS jobs (
        job_id TEXT PRIMARY KEY,
        project_root TEXT NOT NULL,
        mode TEXT NOT NULL,
        provider TEXT NOT NULL,
        model_id TEXT NOT NULL,
        status TEXT NOT NULL,
        config_json TEXT NOT NULL,
        total_units INTEGER NOT NULL,
        completed_units INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_jobs_project_updated ON jobs (project_root, updated_at);",
    """
    CREATE TABLE IF NOT EXISTS job_unit_progress (
        job_id TEXT NOT NULL,
        unit_id TEXT NOT NULL,
        file_name TEXT NOT NULL,
        cache_key TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('pending', 'translated', 'quarantined', 'skipped')),
        error_detail TEXT,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (job_id, unit_id),
        FOREIGN KEY (job_id) REFERENCES jobs(job_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_job_progress_status
        ON job_unit_progress (job_id, status)
    """,
    # Secondary index on rowid-backed table implicitly orders matching rows by rowid ASC.
    """
    CREATE INDEX IF NOT EXISTS idx_job_progress_job_id
        ON job_unit_progress (job_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS unit_repairs (
        job_id TEXT NOT NULL,
        unit_id TEXT NOT NULL,
        source_lang TEXT NOT NULL,
        source_hash TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('accepted', 'rejected', 'failed', 'skipped')),
        origin_tier TEXT NOT NULL DEFAULT '',
        original_text TEXT NOT NULL DEFAULT '',
        repaired_text TEXT,
        qa_flags_before TEXT NOT NULL DEFAULT '[]',
        qa_flags_after TEXT NOT NULL DEFAULT '[]',
        provider TEXT NOT NULL DEFAULT '',
        model TEXT NOT NULL DEFAULT '',
        prompt_version TEXT NOT NULL DEFAULT '',
        attempts INTEGER NOT NULL DEFAULT 0,
        last_error TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (job_id, unit_id, source_lang, source_hash),
        FOREIGN KEY (job_id) REFERENCES jobs(job_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_unit_repairs_job_lang_status
        ON unit_repairs (job_id, source_lang, status)
    """,
)

_UPSERT_UNIT_REPAIR_SQL = """
INSERT INTO unit_repairs (
    job_id, unit_id, source_lang, source_hash, status,
    origin_tier, original_text, repaired_text,
    qa_flags_before, qa_flags_after,
    provider, model, prompt_version, attempts, last_error,
    created_at, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(job_id, unit_id, source_lang, source_hash) DO UPDATE SET
    status = excluded.status,
    origin_tier = excluded.origin_tier,
    original_text = excluded.original_text,
    repaired_text = excluded.repaired_text,
    qa_flags_before = excluded.qa_flags_before,
    qa_flags_after = excluded.qa_flags_after,
    provider = excluded.provider,
    model = excluded.model,
    prompt_version = excluded.prompt_version,
    attempts = excluded.attempts,
    last_error = excluded.last_error,
    updated_at = excluded.updated_at;
"""

_UPSERT_GUARDED_SQL = """
INSERT INTO translations (
    cache_key, source_hash, context_bucket, speaker_id,
    mode, provider, model_id, source_text, translated_text,
    origin, qa_flags, updated_at, source_lang
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(cache_key) DO UPDATE SET
    source_hash = excluded.source_hash,
    context_bucket = excluded.context_bucket,
    speaker_id = excluded.speaker_id,
    mode = excluded.mode,
    provider = excluded.provider,
    model_id = excluded.model_id,
    source_text = excluded.source_text,
    translated_text = excluded.translated_text,
    origin = excluded.origin,
    qa_flags = excluded.qa_flags,
    updated_at = excluded.updated_at,
    source_lang = excluded.source_lang
WHERE translations.origin != 'human_edit';
"""

_UPSERT_UNCONDITIONAL_SQL = """
INSERT INTO translations (
    cache_key, source_hash, context_bucket, speaker_id,
    mode, provider, model_id, source_text, translated_text,
    origin, qa_flags, updated_at, source_lang
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(cache_key) DO UPDATE SET
    source_hash = excluded.source_hash,
    context_bucket = excluded.context_bucket,
    speaker_id = excluded.speaker_id,
    mode = excluded.mode,
    provider = excluded.provider,
    model_id = excluded.model_id,
    source_text = excluded.source_text,
    translated_text = excluded.translated_text,
    origin = excluded.origin,
    qa_flags = excluded.qa_flags,
    updated_at = excluded.updated_at,
    source_lang = excluded.source_lang;
"""


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def hash_source_text(normalized_source: str) -> str:
    """Compute SHA-256 hex digest of normalized source text."""
    return hashlib.sha256(normalized_source.encode("utf-8")).hexdigest()


def compute_free_rules_fingerprint(
    rules_path: Path | None = None,
    phrases_path: Path | None = None,
    forbidden_words_path: Path | None = None,
    *,
    source_lang: str = "en",
) -> str:
    """Compute deterministic SHA-256 hex digest over Mode Free YAML rule & phrase assets."""
    r_path = rules_path or _DEFAULT_POSTEDIT_RULES_PATH
    p_path = phrases_path or (get_data_dir(source_lang) / "short_phrases_id.json")
    fw_path = forbidden_words_path or _DEFAULT_FORBIDDEN_WORDS_PATH
    rules_digest = hashlib.sha256(
        r_path.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    ).hexdigest()
    phrases_digest = hashlib.sha256(
        p_path.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    ).hexdigest()
    fw_digest = hashlib.sha256(
        fw_path.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    ).hexdigest()
    return hashlib.sha256(f"{rules_digest}:{phrases_digest}:{fw_digest}".encode()).hexdigest()


def hash_canonical_json(data: Any) -> str:
    """Compute deterministic SHA-256 hex digest of JSON-serializable metadata."""
    return canonical_json_sha256(data)


class JobLockConflictError(RuntimeError):
    """Raised when another active process already holds the workspace `.job.lock`."""


def is_pid_alive(pid: int) -> bool:
    """Return True if a local OS process with `pid` appears to be alive."""
    if type(pid) is not int or pid <= 0:
        return False
    if os.name == "nt":
        process_query_limited_info = 0x1000
        still_active = 259
        error_access_denied = 5
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.GetExitCodeProcess.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_ulong),
        ]
        kernel32.GetExitCodeProcess.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        handle = kernel32.OpenProcess(process_query_limited_info, False, pid)
        if not handle:
            return ctypes.get_last_error() == error_access_denied
        try:
            exit_code = ctypes.c_ulong(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return int(exit_code.value) == still_active
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _is_hardlinked_stat(st: os.stat_result) -> bool:
    return stat.S_ISREG(st.st_mode) and getattr(st, "st_nlink", 1) > 1


def _read_lock_metadata(lock_path: Path) -> dict[str, Any] | None:
    try:
        raw = lock_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        data = json.loads(raw)
    except (ValueError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _has_live_job_lock(
    lock_path: Path,
    *,
    ignore_current_pid: bool = False,
) -> bool:
    if not lock_path.exists():
        return False
    meta = _read_lock_metadata(lock_path)
    if meta is None:
        return False
    pid = meta.get("pid")
    if not (isinstance(pid, int) and not isinstance(pid, bool)):
        return False
    if ignore_current_pid and pid == os.getpid():
        return False
    return is_pid_alive(pid)


def _verify_windows_lock_handle(
    kernel32: Any,
    handle: Any,
    lock_path: Path,
    project_root: Path | None,
) -> None:
    """Reject Windows reparse points and handles resolved outside `project_root`."""
    from ctypes import wintypes

    from lokarpg.web.security import InputValidationError

    file_attribute_reparse_point = 0x400

    class _FileTime(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    class _ByHandleFileInformation(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", _FileTime),
            ("ftLastAccessTime", _FileTime),
            ("ftLastWriteTime", _FileTime),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]

    kernel32.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_ByHandleFileInformation),
    ]
    kernel32.GetFileInformationByHandle.restype = wintypes.BOOL
    info = _ByHandleFileInformation()
    if kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)) and (
        info.dwFileAttributes & file_attribute_reparse_point
    ):
        raise InputValidationError(
            f"File .job.lock tidak aman (reparse point/symlink): {lock_path}"
        )

    if project_root is None:
        return

    kernel32.GetFinalPathNameByHandleW.argtypes = [
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    kernel32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    buf_len = 512
    buf = ctypes.create_unicode_buffer(buf_len)
    needed = int(kernel32.GetFinalPathNameByHandleW(handle, buf, buf_len, 0))
    if needed >= buf_len:
        buf = ctypes.create_unicode_buffer(needed + 2)
        needed = int(kernel32.GetFinalPathNameByHandleW(handle, buf, needed + 2, 0))
    if needed <= 0:
        err = ctypes.get_last_error()
        raise OSError(0, ctypes.FormatError(err), str(lock_path), err)

    final_raw = buf.value
    if final_raw.startswith("\\\\?\\UNC\\"):
        final_norm = "\\\\" + final_raw[8:]
    elif final_raw.startswith("\\\\?\\"):
        final_norm = final_raw[4:]
    else:
        final_norm = final_raw

    resolved_root = os.path.normcase(os.path.abspath(str(project_root.resolve())))
    resolved_final = os.path.normcase(os.path.abspath(final_norm))
    try:
        common = os.path.commonpath([resolved_root, resolved_final])
    except ValueError:
        common = ""
    if common != resolved_root:
        raise InputValidationError(
            f"File .job.lock keluar dari root proyek melalui junction/symlink: {lock_path}"
        )


def _open_job_lock_fd(
    lock_path: Path,
    *,
    project_root: Path | None = None,
) -> tuple[int, bool]:
    """Open `.job.lock` with non-inheritable OS handle and return `(fd, created_new)`."""
    if os.name == "nt":
        import msvcrt
        from ctypes import wintypes

        generic_read = 0x80000000
        generic_write = 0x40000000
        file_share_read = 0x00000001
        file_share_write = 0x00000002
        open_always = 4
        file_attribute_normal = 0x80
        file_flag_open_reparse_point = 0x00200000
        error_already_exists = 183
        invalid_handle_value = ctypes.c_void_p(-1).value

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        kernel32.CreateFileW.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        # Omit FILE_SHARE_DELETE so unlink/replace cannot drop a live held lock.
        handle = kernel32.CreateFileW(
            str(lock_path),
            generic_read | generic_write,
            file_share_read | file_share_write,
            None,
            open_always,
            file_attribute_normal | file_flag_open_reparse_point,
            None,
        )
        if not handle or handle == invalid_handle_value:
            err = ctypes.get_last_error()
            raise OSError(0, ctypes.FormatError(err), str(lock_path), err)
        created_new = ctypes.get_last_error() != error_already_exists
        try:
            _verify_windows_lock_handle(kernel32, handle, lock_path, project_root)
            fd = msvcrt.open_osfhandle(int(handle), os.O_RDWR)
        except BaseException:
            kernel32.CloseHandle(handle)
            raise
        try:
            os.set_inheritable(fd, False)
        except BaseException:
            with suppress(OSError):
                os.close(fd)
            raise
        return fd, created_new

    import errno

    from lokarpg.web.security import InputValidationError

    nofollow = getattr(os, "O_NOFOLLOW", 0)
    symlink_errnos = tuple(
        err for err in (errno.ELOOP, getattr(errno, "EMLINK", None)) if err is not None
    )
    dir_symlink_errnos = (*symlink_errnos, errno.ENOTDIR)

    if project_root is not None:
        root_resolved = project_root.resolve()
        rel: Path | None = None
        for base in (project_root, root_resolved):
            try:
                rel = lock_path.relative_to(base)
                break
            except ValueError:
                continue
        if rel is None or not rel.parts or ".." in rel.parts:
            raise InputValidationError(f"File .job.lock keluar dari root proyek: {lock_path}")
        o_directory = getattr(os, "O_DIRECTORY", 0)
        cur_fd = os.open(str(root_resolved), os.O_RDONLY | o_directory)
        try:
            for part in rel.parts[:-1]:
                if part in ("", "."):
                    continue
                try:
                    next_fd = os.open(
                        part,
                        os.O_RDONLY | o_directory | nofollow,
                        dir_fd=cur_fd,
                    )
                except OSError as exc:
                    if exc.errno in dir_symlink_errnos:
                        raise InputValidationError(
                            f"File .job.lock keluar dari root proyek melalui symlink: {lock_path}"
                        ) from None
                    raise
                os.close(cur_fd)
                cur_fd = next_fd
            lock_name = rel.parts[-1]
            try:
                fd = os.open(
                    lock_name,
                    os.O_CREAT | os.O_EXCL | os.O_RDWR | nofollow,
                    0o600,
                    dir_fd=cur_fd,
                )
                created_new = True
            except FileExistsError:
                try:
                    fd = os.open(lock_name, os.O_RDWR | nofollow, dir_fd=cur_fd)
                except OSError as exc:
                    if exc.errno in dir_symlink_errnos:
                        raise InputValidationError(
                            f"File .job.lock tidak aman (symlink): {lock_path}"
                        ) from None
                    raise
                created_new = False
            except OSError as exc:
                if exc.errno in dir_symlink_errnos:
                    raise InputValidationError(
                        f"File .job.lock tidak aman (symlink): {lock_path}"
                    ) from None
                raise
        finally:
            with suppress(OSError):
                os.close(cur_fd)
    else:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR | nofollow, 0o600)
            created_new = True
        except FileExistsError:
            try:
                fd = os.open(str(lock_path), os.O_RDWR | nofollow)
            except OSError as exc:
                if exc.errno in symlink_errnos:
                    raise InputValidationError(
                        f"File .job.lock tidak aman (symlink): {lock_path}"
                    ) from None
                raise
            created_new = False
        except OSError as exc:
            if exc.errno in symlink_errnos:
                raise InputValidationError(
                    f"File .job.lock tidak aman (symlink): {lock_path}"
                ) from None
            raise
    try:
        os.set_inheritable(fd, False)
    except BaseException:
        with suppress(OSError):
            os.close(fd)
        raise
    return fd, created_new


def _try_lock_fd(fd: int) -> bool:
    """Attempt a non-blocking exclusive OS lock without extending file size."""
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, _JOB_LOCK_OFFSET, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

    import errno
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN):
            return False
        raise
    return True


def _unlock_and_close_fd(fd: int, *, locked: bool) -> None:
    """Release OS lock if held and close the underlying descriptor safely."""
    try:
        if locked:
            if os.name == "nt":
                import msvcrt

                with suppress(OSError):
                    os.lseek(fd, _JOB_LOCK_OFFSET, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                with suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        with suppress(OSError):
            os.close(fd)


def _write_lock_payload_fd(fd: int, payload: bytes) -> None:
    """Rewrite `.job.lock` metadata in-place at offset 0 so st_size == len(payload)."""
    os.lseek(fd, 0, os.SEEK_SET)
    os.ftruncate(fd, 0)
    view = memoryview(payload)
    written = 0
    while written < len(payload):
        step = os.write(fd, view[written:])
        if step <= 0:
            raise OSError("Short write updating .job.lock")
        written += step


class WorkspaceJobLock:
    """Cross-process OS-locked advisory `.job.lock` file guarding a game workspace."""

    def __init__(
        self,
        project_root: Path,
        *,
        source: str = "cli",
        work_dir: Path | None = None,
    ) -> None:
        from lokarpg._paths import resolve_game_work_dir
        from lokarpg.web.security import assert_safe_workspace_path

        self.project_root = project_root.resolve()
        self.work_dir = (
            work_dir
            if work_dir is not None
            else resolve_game_work_dir(self.project_root, validate=True)
        )
        self.lock_path = self.work_dir / ".job.lock"
        assert_safe_workspace_path(self.lock_path, self.project_root, label=".job.lock")
        self.source = source
        self._token = uuid.uuid4().hex
        self._fd: int | None = None
        self._os_locked = False
        self._acquired = False

    def _wait_for_fresh_empty_metadata(self) -> dict[str, Any] | None:
        meta = _read_lock_metadata(self.lock_path)
        if meta is not None:
            return meta
        for _ in range(5):
            try:
                stat = self.lock_path.stat()
            except OSError:
                return None
            age = max(0.0, time.time() - stat.st_mtime)
            if stat.st_size > 0 or age >= 2.0:
                break
            time.sleep(0.05)
            meta = _read_lock_metadata(self.lock_path)
            if meta is not None:
                return meta
        return None

    def _raise_lock_conflict(self, meta: dict[str, Any] | None, *, fallback_msg: str) -> None:
        holder_pid = meta.get("pid") if meta else None
        if isinstance(holder_pid, int) and not isinstance(holder_pid, bool):
            holder_src = meta.get("source", "lain") if meta else "lain"
            raise JobLockConflictError(
                f"Proyek sedang dikunci oleh proses {holder_src} aktif (PID {holder_pid})."
            ) from None
        raise JobLockConflictError(fallback_msg) from None

    def acquire(self) -> Self:
        from lokarpg.web.security import InputValidationError, assert_safe_workspace_path

        assert_safe_workspace_path(self.lock_path, self.project_root, label=".job.lock")
        self.work_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {
                "pid": os.getpid(),
                "token": self._token,
                "started_at": _utc_now_iso(),
                "source": self.source,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        for _attempt in range(3):
            assert_safe_workspace_path(self.lock_path, self.project_root, label=".job.lock")
            try:
                pre_stat = os.lstat(self.lock_path)
            except FileNotFoundError:
                pass
            else:
                if stat.S_ISLNK(pre_stat.st_mode):
                    raise InputValidationError(
                        f"File .job.lock tidak aman (symlink): {self.lock_path}"
                    )
                if _is_hardlinked_stat(pre_stat):
                    raise JobLockConflictError(
                        f"File .job.lock tidak aman (hard link, st_nlink={pre_stat.st_nlink})."
                    )
            try:
                fd, created_new = _open_job_lock_fd(self.lock_path, project_root=self.project_root)
            except FileNotFoundError:
                continue
            locked = False
            is_hardlink = False
            try:
                locked = _try_lock_fd(fd)
                if not locked:
                    meta = self._wait_for_fresh_empty_metadata()
                    self._raise_lock_conflict(
                        meta,
                        fallback_msg="Proyek sedang dikunci oleh proses lain yang aktif.",
                    )
                fd_stat = os.fstat(fd)
                if _is_hardlinked_stat(fd_stat):
                    is_hardlink = True
                    raise JobLockConflictError(
                        f"File .job.lock tidak aman (hard link, st_nlink={fd_stat.st_nlink})."
                    )
                if os.name != "nt":
                    try:
                        path_stat = os.lstat(self.lock_path)
                    except FileNotFoundError:
                        _unlock_and_close_fd(fd, locked=True)
                        fd = -1
                        continue
                    if stat.S_ISLNK(path_stat.st_mode):
                        is_hardlink = True
                        raise InputValidationError(
                            f"File .job.lock tidak aman (symlink): {self.lock_path}"
                        )
                    if _is_hardlinked_stat(path_stat):
                        is_hardlink = True
                        raise JobLockConflictError(
                            f"File .job.lock tidak aman (hard link, st_nlink={path_stat.st_nlink})."
                        )
                    if (fd_stat.st_ino, fd_stat.st_dev) != (path_stat.st_ino, path_stat.st_dev):
                        _unlock_and_close_fd(fd, locked=True)
                        fd = -1
                        continue
                    try:
                        assert_safe_workspace_path(
                            self.lock_path,
                            self.project_root,
                            label=".job.lock",
                        )
                    except InputValidationError:
                        is_hardlink = True
                        raise
                if not created_new:
                    meta = self._wait_for_fresh_empty_metadata()
                    holder_pid = meta.get("pid") if meta else None
                    if (
                        isinstance(holder_pid, int)
                        and not isinstance(holder_pid, bool)
                        and is_pid_alive(holder_pid)
                    ):
                        self._raise_lock_conflict(
                            meta,
                            fallback_msg="Proyek sedang dikunci oleh proses lain yang aktif.",
                        )
                    if meta is None:
                        try:
                            stat_info = self.lock_path.stat()
                            if (
                                stat_info.st_size == 0
                                and max(0.0, time.time() - stat_info.st_mtime) < 2.0
                            ):
                                raise JobLockConflictError(
                                    "Proyek sedang dikunci oleh proses lain yang sedang dimulai."
                                ) from None
                        except OSError:
                            pass
                _write_lock_payload_fd(fd, payload)
                self._fd = fd
                self._os_locked = True
                self._acquired = True
                return self
            except BaseException:
                if fd >= 0:
                    can_unlink = created_new and not is_hardlink and (os.name == "nt" or locked)
                    if can_unlink:
                        try:
                            if _is_hardlinked_stat(os.fstat(fd)):
                                can_unlink = False
                        except OSError:
                            can_unlink = False
                    if can_unlink:
                        try:
                            if _is_hardlinked_stat(os.lstat(self.lock_path)):
                                can_unlink = False
                        except OSError:
                            can_unlink = False
                    if os.name == "nt":
                        _unlock_and_close_fd(fd, locked=locked)
                        if can_unlink:
                            try:
                                if not _is_hardlinked_stat(os.lstat(self.lock_path)):
                                    self.lock_path.unlink(missing_ok=True)
                            except OSError:
                                pass
                    else:
                        if can_unlink:
                            with suppress(OSError):
                                self.lock_path.unlink(missing_ok=True)
                        _unlock_and_close_fd(fd, locked=locked)
                raise
        raise JobLockConflictError("Gagal membuat .job.lock.")

    def release(self) -> None:
        if not self._acquired:
            return
        self._acquired = False
        fd = self._fd
        locked = self._os_locked
        self._fd = None
        self._os_locked = False
        fd_closed = False
        should_unlink = False
        try:
            from lokarpg.web.security import InputValidationError, assert_safe_workspace_path

            path_safe = True
            try:
                assert_safe_workspace_path(self.lock_path, self.project_root, label=".job.lock")
            except (InputValidationError, OSError, ValueError):
                path_safe = False
            meta = _read_lock_metadata(self.lock_path) if path_safe else None
            is_hardlink = False
            if fd is not None:
                with suppress(OSError):
                    is_hardlink = _is_hardlinked_stat(os.fstat(fd))
            if not is_hardlink:
                with suppress(OSError):
                    is_hardlink = _is_hardlinked_stat(os.lstat(self.lock_path))
            should_unlink = (
                path_safe
                and meta is not None
                and meta.get("token") == self._token
                and not is_hardlink
            )
            if os.name == "nt":
                if fd is not None:
                    fd_closed = True
                    _unlock_and_close_fd(fd, locked=locked)
                if should_unlink:
                    with suppress(OSError):
                        self.lock_path.unlink(missing_ok=True)
            else:
                if should_unlink:
                    with suppress(OSError):
                        self.lock_path.unlink(missing_ok=True)
        finally:
            if fd is not None and not fd_closed:
                _unlock_and_close_fd(fd, locked=locked)

    def __enter__(self) -> Self:
        return self.acquire()

    def __exit__(self, *_exc: object) -> None:
        self.release()


def _normalize_qa_forbidden_for_key(
    qa_forbidden_words: Sequence[Any] | set[str] | frozenset[str] | None,
) -> list[str]:
    if not qa_forbidden_words:
        return []
    out: set[str] = set()
    for entry in qa_forbidden_words:
        if isinstance(entry, str):
            cleaned = entry.strip()
            if cleaned:
                out.add(cleaned)
        elif isinstance(entry, Mapping):
            out.add(
                json.dumps(
                    dict(entry),
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                )
            )
    return sorted(out)


def build_cache_key(
    mode: str,
    provider: str,
    model_id: str,
    prompt_ver: str,
    glossary_hash: str,
    pronoun_matrix_hash: str,
    style_guide_hash: str,
    speaker_id: str,
    context_bucket: str,
    normalized_source: str,
    *,
    source_lang: str = "en",
    temperature: float | None = None,
    extra_params: Mapping[str, Any] | None = None,
    enable_mz_slug_macros: bool = True,
    qa_forbidden_words: Sequence[Any] | set[str] | frozenset[str] | None = None,
    base_url: str | None = None,
) -> str:
    """Build a collision-free SHA-256 cache key across all translation dimensions."""
    key_parts: list[Any] = [
        mode,
        provider,
        model_id,
        prompt_ver,
        glossary_hash,
        pronoun_matrix_hash,
        style_guide_hash,
        speaker_id,
        context_bucket,
        normalized_source,
    ]
    if source_lang != "en":
        key_parts.append(source_lang)
    # Only append non-default knobs so legacy default hashes stay byte-for-byte identical.
    if temperature is not None:
        temp_val = round(float(temperature), 6)
        if temp_val != 0.2:
            key_parts.append(["temp", temp_val])
    if extra_params:
        key_parts.append(
            [
                "extra",
                json.dumps(
                    dict(extra_params),
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                ),
            ]
        )
    if not enable_mz_slug_macros:
        key_parts.append(["mz_slug", False])
    norm_forbidden = _normalize_qa_forbidden_for_key(qa_forbidden_words)
    if norm_forbidden:
        key_parts.append(["qa_forb", norm_forbidden])
    if base_url and base_url.strip():
        key_parts.append(["base_url", base_url.strip().rstrip("/")])
    payload = json.dumps(
        key_parts,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _is_secret_key_name(key: str) -> bool:
    normalized = key.strip().lower().replace("-", "_")
    if normalized in _SAFE_TOKEN_KEYS:
        return False
    if normalized in _SECRET_EXACT_KEYS:
        return True
    if any(sub in normalized for sub in _SECRET_KEY_SUBSTRINGS):
        return True
    return "token" in normalized and not normalized.endswith("_tokens")


def assert_no_secrets(value: Any, *, field_path: str = "config") -> None:
    """Reject secret keys or credential patterns before persisting job configuration."""
    if isinstance(value, SecretStr):
        raise CacheSecurityError(f"Refusing to persist SecretStr value in SQLite: {field_path}")

    if isinstance(value, Mapping):
        for k, v in value.items():
            key_str = str(k)
            child_path = f"{field_path}.{key_str}"
            if _is_secret_key_name(key_str):
                raise CacheSecurityError(f"Refusing to persist secret key in SQLite: {child_path}")
            assert_no_secrets(v, field_path=child_path)
        return

    if isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            assert_no_secrets(item, field_path=f"{field_path}[{idx}]")
        return

    if isinstance(value, (bytes, bytearray, memoryview)):
        decoded_bytes = bytes(value).decode("utf-8", errors="ignore")
        assert_no_secrets(decoded_bytes, field_path=field_path)
        return

    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith(("{", "[")):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, (dict, list)):
                assert_no_secrets(parsed, field_path=field_path)
                return
        if _SECRET_VALUE_RE.search(value):
            raise CacheSecurityError(
                f"Refusing to persist credential-like value in SQLite: {field_path}"
            )
        candidate = value
        for _ in range(4):
            if "%" not in candidate:
                break
            unquoted = urllib.parse.unquote(candidate)
            if unquoted == candidate:
                break
            if _SECRET_VALUE_RE.search(unquoted):
                raise CacheSecurityError(
                    f"Refusing to persist credential-like value in SQLite: {field_path}"
                )
            candidate = unquoted


def _row_to_cache_entry(row: sqlite3.Row) -> CacheEntry:
    raw_flags = json.loads(row["qa_flags"])
    flags = tuple(str(f) for f in raw_flags) if isinstance(raw_flags, list) else ()
    return CacheEntry(
        cache_key=row["cache_key"],
        source_hash=row["source_hash"],
        context_bucket=row["context_bucket"],
        speaker_id=row["speaker_id"],
        mode=row["mode"],
        provider=row["provider"],
        model_id=row["model_id"],
        source_text=row["source_text"],
        translated_text=row["translated_text"],
        origin=row["origin"],
        qa_flags=flags,
        updated_at=row["updated_at"],
        source_lang=row["source_lang"] or "en",
    )


def _row_to_job_record(row: sqlite3.Row) -> JobRecord:
    return JobRecord(
        job_id=row["job_id"],
        project_root=row["project_root"],
        mode=row["mode"],
        provider=row["provider"],
        model_id=row["model_id"],
        status=row["status"],
        config_json=row["config_json"],
        total_units=row["total_units"],
        completed_units=row["completed_units"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_progress_record(row: sqlite3.Row) -> UnitProgressRecord:
    return UnitProgressRecord(
        job_id=row["job_id"],
        unit_id=row["unit_id"],
        file_name=row["file_name"],
        cache_key=row["cache_key"],
        status=row["status"],
        error_detail=row["error_detail"],
        updated_at=row["updated_at"],
    )


def _parse_json_str_tuple(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, str) or not raw:
        return ()
    try:
        parsed = json.loads(raw)
    except ValueError:
        return ()
    return tuple(str(item) for item in parsed) if isinstance(parsed, list) else ()


def _row_to_unit_repair_record(row: sqlite3.Row) -> UnitRepairRecord:
    return UnitRepairRecord(
        job_id=row["job_id"],
        unit_id=row["unit_id"],
        source_lang=row["source_lang"] or "en",
        source_hash=row["source_hash"],
        status=row["status"],
        origin_tier=row["origin_tier"] or "",
        original_text=row["original_text"] or "",
        repaired_text=row["repaired_text"],
        qa_flags_before=_parse_json_str_tuple(row["qa_flags_before"]),
        qa_flags_after=_parse_json_str_tuple(row["qa_flags_after"]),
        provider=row["provider"] or "",
        model=row["model"] or "",
        prompt_version=row["prompt_version"] or "",
        attempts=int(row["attempts"] or 0),
        last_error=row["last_error"],
        created_at=row["created_at"] or "",
        updated_at=row["updated_at"] or "",
    )


def _dedup_translation_batch(
    entries: Sequence[CacheEntry],
    allow_overwrite_human: bool,
) -> list[CacheEntry]:
    deduped: dict[str, CacheEntry] = {}
    for entry in entries:
        existing = deduped.get(entry.cache_key)
        if existing is None or allow_overwrite_human or existing.origin != "human_edit":
            deduped[entry.cache_key] = entry
    return list(deduped.values())


class _StaleDispatchAbortedError(RuntimeError):
    """Raised under TranslationCache._lock when an expired/aborted batch attempts late commit."""


_ACTIVE_DISPATCH_TLS = threading.local()


def _execute_write_batch(
    cache: TranslationCache,
    batch: list[tuple[str, Any, bool, asyncio.Future[Any] | None]],
) -> list[Any]:
    results: list[Any] = [None] * len(batch)

    def run_ops(conn: sqlite3.Connection) -> None:
        idx = 0
        while idx < len(batch):
            op, payload, flag, _ = batch[idx]
            if op == "upsert_translations":
                # Execute each caller's batch in the shared tx for exact row counts.
                results[idx] = cache._upsert_translations_in_tx(
                    conn,
                    payload,
                    allow_overwrite_human=flag,
                )
                idx += 1
                continue

            if op == "mark_unit_progress":
                merged_updates: list[UnitProgressRecord] = list(payload)
                end = idx + 1
                while end < len(batch) and batch[end][0] == "mark_unit_progress":
                    merged_updates.extend(batch[end][1])
                    end += 1
                cache._mark_unit_progress_in_tx(conn, merged_updates)
                idx = end
                continue

            if op == "update_job_status":
                job_id, status = payload
                cache._update_job_status_in_tx(conn, job_id, status)
            idx += 1

    try:
        cache._run_write_tx(run_ops)
    except _StaleDispatchAbortedError:
        return [None] * len(batch)
    return results


def _resolve_unfinished_futures(
    batch: Sequence[tuple[str, Any, bool, asyncio.Future[Any] | None]],
    exc: BaseException | None = None,
) -> None:
    for _, _, _, fut in batch:
        if fut is None or fut.done():
            continue
        if exc is not None:
            fut.set_exception(exc)
        else:
            fut.cancel()


def _drain_items_sync(
    cache: TranslationCache,
    pending: Sequence[tuple[str, Any, bool, asyncio.Future[Any] | None]],
) -> None:
    if not pending:
        return
    if cache._closed:
        _resolve_unfinished_futures(pending, RuntimeError("TranslationCache is closed"))
        return
    try:
        results = _execute_write_batch(cache, list(pending))
    except BaseException as exc:
        _resolve_unfinished_futures(pending, exc)
        raise
    for idx, (_, _, _, fut) in enumerate(pending):
        if fut is not None and not fut.done():
            fut.set_result(results[idx])


class _ActiveDispatch:
    """Tracks an in-flight batch execution across asyncio task and worker thread."""

    __slots__ = ("aborted", "batch", "done_ev", "expired", "lock", "started")

    def __init__(
        self,
        batch: list[tuple[str, Any, bool, asyncio.Future[Any] | None]],
        done_ev: threading.Event,
        lock: threading.Lock,
    ) -> None:
        self.batch = batch
        self.done_ev = done_ev
        self.lock = lock
        self.started = False
        self.aborted = False
        self.expired = False


class AsyncCacheWriter:
    """Single-writer asyncio.Queue coordinator preventing SQLite lock contention."""

    def __init__(
        self,
        cache: TranslationCache,
        *,
        max_batch_size: int = 64,
        close_timeout: float = 5.0,
    ) -> None:
        self._cache = cache
        self._max_batch_size = max(1, max_batch_size)
        self._close_timeout = max(0.01, float(close_timeout))
        self._effective_wait_timeout = self._close_timeout
        self._queue: asyncio.Queue[tuple[str, Any, bool, asyncio.Future[Any] | None] | None] = (
            asyncio.Queue()
        )
        self._task: asyncio.Task[None] | None = None
        self._active_batch: list[tuple[str, Any, bool, asyncio.Future[Any] | None]] | None = None
        self._active_dispatch: _ActiveDispatch | None = None
        self._unstarted_batches: list[list[tuple[str, Any, bool, asyncio.Future[Any] | None]]] = []
        self._in_flight_done: threading.Event | None = None
        self._close_state: Literal["open", "closing", "closed"] = "open"
        self._close_owns_drain = False
        self._drain_completed = False
        self._close_done_event: asyncio.Event | None = None
        self._closed = False

    async def __aenter__(self) -> Self:
        self._task = asyncio.create_task(self._writer_loop())
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    def _pop_pending_items(
        self,
    ) -> list[tuple[str, Any, bool, asyncio.Future[Any] | None]]:
        pending: list[tuple[str, Any, bool, asyncio.Future[Any] | None]] = []
        if self._unstarted_batches:
            for batch in self._unstarted_batches:
                pending.extend(batch)
            self._unstarted_batches.clear()
        while True:
            try:
                item = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if item is not None:
                pending.append(item)
        return pending

    def _is_drain_sync_overridden(self) -> bool:
        return (
            "_drain_pending_sync" in self.__dict__
            or type(self)._drain_pending_sync is not _BASE_DRAIN_PENDING_SYNC
        )

    def _is_wait_async_overridden(self) -> bool:
        return (
            "_wait_in_flight_executor_async" in self.__dict__
            or type(self)._wait_in_flight_executor_async is not _BASE_WAIT_IN_FLIGHT_EXECUTOR_ASYNC
        )

    def _drain_pending_sync(self) -> None:
        pending = self._pop_pending_items()
        _drain_items_sync(self._cache, pending)

    def _reclaim_unstarted_active_batch(self) -> None:
        dispatch = self._active_dispatch
        if dispatch is not None:
            with dispatch.lock:
                if not dispatch.started:
                    dispatch.aborted = True
                    unstarted = True
                else:
                    unstarted = False
            if unstarted:
                dispatch.done_ev.set()
                if self._in_flight_done is dispatch.done_ev:
                    self._in_flight_done = None
                if not any(b is dispatch.batch for b in self._unstarted_batches):
                    self._unstarted_batches.insert(0, dispatch.batch)
                if self._active_batch is dispatch.batch:
                    self._active_batch = None
                self._active_dispatch = None
            return
        if self._active_batch is not None:
            if not any(b is self._active_batch for b in self._unstarted_batches):
                self._unstarted_batches.insert(0, self._active_batch)
            self._active_batch = None

    async def _drain_pending_async(self) -> None:
        pending = self._pop_pending_items()
        if not pending:
            return
        if self._cache._closed:
            _resolve_unfinished_futures(pending, RuntimeError("TranslationCache is closed"))
            return
        drain_done = threading.Event()
        state_lock = threading.Lock()
        drain_dispatch = _ActiveDispatch(pending, drain_done, state_lock)
        drain_results: list[Any] | None = None
        drain_exc: BaseException | None = None
        self._in_flight_done = drain_done

        def _run_drain() -> list[Any]:
            nonlocal drain_results, drain_exc
            with state_lock:
                if drain_dispatch.aborted or drain_dispatch.expired:
                    drain_done.set()
                    return []
                drain_dispatch.started = True
            prev_dispatch = getattr(_ACTIVE_DISPATCH_TLS, "current", None)
            _ACTIVE_DISPATCH_TLS.current = drain_dispatch
            try:
                res = _execute_write_batch(self._cache, pending)
                drain_results = res
                return res
            except BaseException as exc:
                drain_exc = exc
                raise
            finally:
                _ACTIVE_DISPATCH_TLS.current = prev_dispatch
                drain_done.set()

        try:
            results = await asyncio.wait_for(
                asyncio.to_thread(_run_drain),
                timeout=self._effective_wait_timeout,
            )
        except TimeoutError:
            with state_lock:
                drain_dispatch.expired = True
                if not drain_dispatch.started:
                    drain_dispatch.aborted = True
                    drain_done.set()
            _resolve_unfinished_futures(
                pending,
                TimeoutError(
                    "In-flight AsyncCacheWriter batch did not finish before close timeout"
                ),
            )
            return
        except BaseException as exc:
            if isinstance(exc, asyncio.CancelledError):
                with state_lock:
                    unstarted = not drain_dispatch.started
                    if unstarted:
                        drain_dispatch.aborted = True
                if unstarted:
                    drain_done.set()
                    _drain_items_sync(self._cache, pending)
                else:
                    settled = drain_done.wait(timeout=self._effective_wait_timeout)
                    if not settled:
                        with state_lock:
                            drain_dispatch.expired = True
                        _resolve_unfinished_futures(
                            pending,
                            TimeoutError(
                                "In-flight AsyncCacheWriter batch did not finish before "
                                "close timeout"
                            ),
                        )
                    elif drain_exc is not None:
                        _resolve_unfinished_futures(pending, drain_exc)
                    elif drain_results is not None:
                        for idx, (_, _, _, fut) in enumerate(pending):
                            if fut is not None and not fut.done():
                                fut.set_result(drain_results[idx])
                    else:
                        _resolve_unfinished_futures(pending)
            else:
                with state_lock:
                    unstarted = not drain_dispatch.started
                    if unstarted:
                        drain_dispatch.aborted = True
                if unstarted:
                    drain_done.set()
                _resolve_unfinished_futures(pending, exc)
            raise
        finally:
            if drain_done.is_set() and self._in_flight_done is drain_done:
                self._in_flight_done = None
        for idx, (_, _, _, fut) in enumerate(pending):
            if fut is not None and not fut.done():
                fut.set_result(results[idx])

    def _wait_in_flight_executor(self) -> bool:
        ev = self._in_flight_done
        if ev is None or ev.is_set():
            return True
        return bool(ev.wait(timeout=self._effective_wait_timeout))

    async def _wait_in_flight_executor_async(self) -> bool:
        ev = self._in_flight_done
        if ev is None or ev.is_set():
            return True
        deadline = time.monotonic() + self._effective_wait_timeout
        while not ev.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(0.005, remaining))
        return True

    def _in_flight_settled(self, waited: object) -> bool:
        if waited is False:
            return False
        ev = self._in_flight_done
        return ev is None or ev.is_set()

    def _expire_in_flight_dispatch(self) -> None:
        dispatch = self._active_dispatch
        if dispatch is not None:
            with dispatch.lock:
                dispatch.expired = True

    def _fail_pending_on_timeout(self) -> None:
        pending = self._pop_pending_items()
        if pending:
            _resolve_unfinished_futures(
                pending,
                TimeoutError(
                    "In-flight AsyncCacheWriter batch did not finish before close timeout"
                ),
            )

    async def close(self, *, timeout: float | None = None) -> None:
        if self._close_state == "closed":
            return
        if self._close_state == "closing":
            done_ev = self._close_done_event
            if done_ev is not None:
                await done_ev.wait()
            return
        self._close_state = "closing"
        self._closed = True
        self._close_owns_drain = True
        done_ev = asyncio.Event()
        self._close_done_event = done_ev
        eff_timeout = self._close_timeout if timeout is None else max(0.01, float(timeout))
        self._effective_wait_timeout = eff_timeout
        task = self._task
        if task is None:
            try:
                if not self._drain_completed:
                    if self._is_drain_sync_overridden():
                        self._drain_pending_sync()
                    else:
                        await self._drain_pending_async()
                    self._drain_completed = True
            finally:
                self._close_state = "closed"
                done_ev.set()
            return
        cancelled = False
        try:
            if not task.done():
                self._queue.put_nowait(None)
                done, pending = await asyncio.wait({task}, timeout=eff_timeout)
                if pending:
                    task.cancel()
                    try:
                        await asyncio.wait({task}, timeout=min(1.0, eff_timeout))
                    except asyncio.CancelledError:
                        cancelled = True
                        raise
                elif task in done and not task.cancelled():
                    task_exc = task.exception()
                    if task_exc is not None:
                        raise task_exc
            elif not task.cancelled():
                task_exc = task.exception()
                if task_exc is not None:
                    raise task_exc
        except asyncio.CancelledError:
            cancelled = True
            task.cancel()
            try:
                await asyncio.wait({task}, timeout=min(1.0, eff_timeout))
            except asyncio.CancelledError:
                pass
            raise
        except BaseException:
            cancelled = True
            task.cancel()
            raise
        finally:
            try:
                self._reclaim_unstarted_active_batch()
                waited: object = True
                if cancelled and not self._is_wait_async_overridden():
                    waited = self._wait_in_flight_executor()
                else:
                    try:
                        waited = await self._wait_in_flight_executor_async()
                    except asyncio.CancelledError:
                        cancelled = True
                        self._reclaim_unstarted_active_batch()
                        waited = self._wait_in_flight_executor()
                        if not self._drain_completed:
                            if self._in_flight_settled(waited):
                                self._drain_pending_sync()
                            else:
                                self._expire_in_flight_dispatch()
                                self._fail_pending_on_timeout()
                            self._drain_completed = True
                        raise
                if not self._drain_completed:
                    self._reclaim_unstarted_active_batch()
                    if self._in_flight_settled(waited):
                        if cancelled or self._is_drain_sync_overridden():
                            self._drain_pending_sync()
                        else:
                            await self._drain_pending_async()
                    else:
                        self._expire_in_flight_dispatch()
                        self._fail_pending_on_timeout()
                    self._drain_completed = True
            finally:
                self._task = None
                self._close_state = "closed"
                done_ev.set()

    async def _submit(self, op: str, payload: Any, flag: bool = False) -> Any:
        if self._closed or self._task is None or self._task.done():
            raise RuntimeError("AsyncCacheWriter is not active")
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        await self._queue.put((op, payload, flag, fut))
        return await fut

    async def upsert_translations(
        self,
        entries: Sequence[CacheEntry],
        *,
        allow_overwrite_human: bool = False,
    ) -> int:
        return int(await self._submit("upsert_translations", list(entries), allow_overwrite_human))

    async def mark_unit_progress(self, updates: Sequence[UnitProgressRecord]) -> None:
        await self._submit("mark_unit_progress", list(updates))

    async def update_job_status(self, job_id: str, status: str) -> None:
        await self._submit("update_job_status", (job_id, status))

    async def flush(self) -> None:
        await self._submit("flush", None)

    async def _writer_loop(self) -> None:
        try:
            while True:
                first = await self._queue.get()
                if first is None:
                    return

                batch: list[tuple[str, Any, bool, asyncio.Future[Any] | None]] = [first]
                stop_after = False
                while len(batch) < self._max_batch_size:
                    try:
                        nxt = self._queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    if nxt is None:
                        stop_after = True
                        break
                    batch.append(nxt)

                self._active_batch = batch
                try:
                    await self._dispatch_batch(batch)
                finally:
                    self._active_batch = None
                if stop_after:
                    return
        except asyncio.CancelledError:
            self._reclaim_unstarted_active_batch()
            if self._active_batch is not None:
                if not any(b is self._active_batch for b in self._unstarted_batches):
                    _resolve_unfinished_futures(self._active_batch)
                self._active_batch = None
            if not self._close_owns_drain:
                waited = self._wait_in_flight_executor()
                if self._in_flight_settled(waited):
                    self._drain_pending_sync()
                else:
                    self._expire_in_flight_dispatch()
                    self._fail_pending_on_timeout()
                self._drain_completed = True
            raise

    async def _dispatch_batch(
        self,
        batch: list[tuple[str, Any, bool, asyncio.Future[Any] | None]],
    ) -> None:
        done_ev = threading.Event()
        state_lock = threading.Lock()
        dispatch = _ActiveDispatch(batch, done_ev, state_lock)
        self._in_flight_done = done_ev
        self._active_dispatch = dispatch

        def _run_batch() -> list[Any]:
            with state_lock:
                if dispatch.aborted or dispatch.expired:
                    done_ev.set()
                    return []
                dispatch.started = True
            prev_dispatch = getattr(_ACTIVE_DISPATCH_TLS, "current", None)
            _ACTIVE_DISPATCH_TLS.current = dispatch
            try:
                return _execute_write_batch(self._cache, batch)
            finally:
                _ACTIVE_DISPATCH_TLS.current = prev_dispatch
                done_ev.set()

        try:
            results = await asyncio.to_thread(_run_batch)
        except (sqlite3.Error, OSError, ValueError, TypeError, RuntimeError) as exc:
            with state_lock:
                unstarted = not dispatch.started
                if unstarted:
                    dispatch.aborted = True
            if unstarted:
                done_ev.set()
                if self._active_batch is batch:
                    self._active_batch = None
            _resolve_unfinished_futures(batch, exc)
        except BaseException as exc:
            if isinstance(exc, asyncio.CancelledError):
                with state_lock:
                    unstarted = not dispatch.started
                    if unstarted:
                        dispatch.aborted = True
                if unstarted:
                    done_ev.set()
                    if self._in_flight_done is done_ev:
                        self._in_flight_done = None
                    if not any(b is batch for b in self._unstarted_batches):
                        self._unstarted_batches.insert(0, batch)
                    if self._active_dispatch is dispatch:
                        self._active_dispatch = None
                else:
                    _resolve_unfinished_futures(batch)
            else:
                with state_lock:
                    unstarted = not dispatch.started
                    if unstarted:
                        dispatch.aborted = True
                if unstarted:
                    done_ev.set()
                    if self._active_batch is batch:
                        self._active_batch = None
                _resolve_unfinished_futures(batch, exc)
            raise
        else:
            for idx, (_, _, _, fut) in enumerate(batch):
                if fut is not None and not fut.done():
                    fut.set_result(results[idx])
        finally:
            if done_ev.is_set():
                if self._in_flight_done is done_ev:
                    self._in_flight_done = None
                if self._active_dispatch is dispatch:
                    self._active_dispatch = None


_BASE_DRAIN_PENDING_SYNC = AsyncCacheWriter._drain_pending_sync
_BASE_WAIT_IN_FLIGHT_EXECUTOR_ASYNC = AsyncCacheWriter._wait_in_flight_executor_async


def _is_corrupt_sqlite_error(exc: sqlite3.DatabaseError) -> bool:
    msg = str(exc).lower()
    if "locked" in msg or "busy" in msg:
        return False
    return any(
        marker in msg
        for marker in (
            "file is not a database",
            "database disk image is malformed",
            "malformed",
            "corrupt",
            "not a database",
        )
    )


def _replace_with_retry(src: Path, dst: Path, *, attempts: int = 3) -> None:
    last_exc: PermissionError | None = None
    for attempt in range(attempts):
        try:
            src.replace(dst)
            return
        except PermissionError as exc:
            last_exc = exc
            if attempt + 1 < attempts:
                time.sleep(0.05 * (attempt + 1))
    assert last_exc is not None
    raise last_exc


def _quarantine_corrupt_db(db_path: Path) -> Path:
    def _has_target_collision(candidate: Path) -> bool:
        if candidate.exists():
            return True
        return any(
            candidate.with_name(f"{candidate.name}{suffix}").exists()
            for suffix in _CORRUPT_SIDECAR_SUFFIXES
        )

    target = db_path.with_name(f"{db_path.name}.corrupt")
    counter = 1
    while _has_target_collision(target):
        target = db_path.with_name(f"{db_path.name}.corrupt.{counter}")
        counter += 1
    moved: list[tuple[Path, Path]] = []
    try:
        _replace_with_retry(db_path, target)
    except PermissionError as exc:
        raise PermissionError(
            f"Cannot quarantine corrupt SQLite database '{db_path}' to '{target}': {exc}"
        ) from exc
    moved.append((db_path, target))
    for suffix in _CORRUPT_SIDECAR_SUFFIXES:
        sidecar = db_path.with_name(f"{db_path.name}{suffix}")
        if not sidecar.exists():
            continue
        sidecar_target = target.with_name(f"{target.name}{suffix}")
        try:
            _replace_with_retry(sidecar, sidecar_target)
        except OSError as replace_exc:
            rollback_errors: list[str] = []
            for orig_src, orig_dst in reversed(moved):
                try:
                    _replace_with_retry(orig_dst, orig_src)
                except OSError as rb_exc:
                    rollback_errors.append(f"{orig_dst}->{orig_src}: {rb_exc}")
            rb_note = (
                f"; rollback errors: {', '.join(rollback_errors)}"
                if rollback_errors
                else f"; rolled back {len(moved)} file(s)"
            )
            raise PermissionError(
                f"Cannot quarantine SQLite sidecar '{sidecar}' to '{sidecar_target}'"
                f"{rb_note}: {replace_exc}"
            ) from replace_exc
        moved.append((sidecar, sidecar_target))
    return target


@dataclass(frozen=True)
class ResolutionSnapshot:
    """Single WAL transaction read snapshot used to resolve effective translations."""

    progress_map: dict[str, UnitProgressRecord]
    entries: dict[str, CacheEntry]
    human_tm: dict[tuple[str, str], CacheEntry]
    repairs: dict[tuple[str, str], UnitRepairRecord]


class TranslationCache:
    """Thread-safe SQLite WAL translation cache, TM store, and resumable job tracker."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path) if str(db_path) != ":memory:" else db_path
        if isinstance(self.db_path, Path):
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn_target = str(self.db_path)
        else:
            conn_target = str(db_path)

        self._lock = threading.RLock()
        self._closed = True
        try:
            self._open_and_init(conn_target)
        except sqlite3.DatabaseError as exc:
            if not isinstance(self.db_path, Path) or not _is_corrupt_sqlite_error(exc):
                raise
            _quarantine_corrupt_db(self.db_path)
            self._open_and_init(conn_target)

    def _open_and_init(self, conn_target: str) -> None:
        # isolation_level=None avoids implicit SQLite transactions before BEGIN IMMEDIATE.
        self._conn = sqlite3.connect(
            conn_target,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.create_function(
            "casefold",
            1,
            lambda val: val.casefold() if isinstance(val, str) else val,
        )
        self._conn.row_factory = sqlite3.Row
        self._closed = False
        try:
            self._init_pragmas_and_schema()
        except BaseException:
            self._conn.close()
            self._closed = True
            raise

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                try:
                    self._conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
                except sqlite3.Error:
                    pass
            finally:
                self._conn.close()
                self._closed = True

    def async_writer(self, *, max_batch_size: int = 64) -> AsyncCacheWriter:
        """Create an async single-writer queue bound to this cache instance."""
        return AsyncCacheWriter(self, max_batch_size=max_batch_size)

    def _init_pragmas_and_schema(self) -> None:
        with self._lock:
            # Set busy_timeout first so WAL mode acquisition honors the 15s wait budget.
            self._conn.execute("PRAGMA busy_timeout=15000;")
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA cache_size=-16000;")
            # Fast-open path: skip BEGIN IMMEDIATE and all DDL when schema is already current.
            current_ver = int(self._conn.execute("PRAGMA user_version;").fetchone()[0])
            if current_ver == SCHEMA_USER_VERSION:
                tables = {
                    row[0]
                    for row in self._conn.execute(
                        "SELECT name FROM sqlite_master "
                        "WHERE type = 'table' "
                        "AND name IN ("
                        "'translations', 'jobs', 'translations_fts', "
                        "'job_unit_progress', 'unit_repairs'"
                        ");"
                    ).fetchall()
                }
                if len(tables) == 5:
                    return
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                current_ver = int(self._conn.execute("PRAGMA user_version;").fetchone()[0])
                table_cols = {
                    row[1] for row in self._conn.execute("PRAGMA table_info(translations);")
                }
                if table_cols and "source_lang" not in table_cols:
                    self._conn.execute(
                        "ALTER TABLE translations "
                        "ADD COLUMN source_lang TEXT NOT NULL DEFAULT 'en';"
                    )
                idx_cols = {
                    row[2]
                    for row in self._conn.execute("PRAGMA index_info('idx_translations_tm');")
                }
                if idx_cols and "source_lang" not in idx_cols:
                    self._conn.execute("DROP INDEX IF EXISTS idx_translations_tm;")
                self._conn.execute("DROP INDEX IF EXISTS idx_translations_non_human;")
                had_fts = (
                    self._conn.execute(
                        "SELECT 1 FROM sqlite_master "
                        "WHERE type = 'table' AND name = 'translations_fts';"
                    ).fetchone()
                    is not None
                )
                for stmt in _SCHEMA_STATEMENTS:
                    self._conn.execute(stmt)
                if current_ver < 3 or not had_fts:
                    self._conn.execute(
                        "INSERT INTO translations_fts(translations_fts) VALUES('rebuild');"
                    )
                if current_ver < SCHEMA_USER_VERSION:
                    self._conn.execute(f"PRAGMA user_version = {SCHEMA_USER_VERSION};")
                self._conn.execute("COMMIT;")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK;")
                raise

    def _ensure_open_locked(self) -> None:
        if self._closed:
            raise RuntimeError("TranslationCache is closed")

    def get_pragmas(self) -> dict[str, Any]:
        """Inspect active SQLite PRAGMA settings."""
        with self._lock:
            self._ensure_open_locked()
            return {
                "journal_mode": self._conn.execute("PRAGMA journal_mode;").fetchone()[0],
                "synchronous": self._conn.execute("PRAGMA synchronous;").fetchone()[0],
                "busy_timeout": self._conn.execute("PRAGMA busy_timeout;").fetchone()[0],
                "foreign_keys": self._conn.execute("PRAGMA foreign_keys;").fetchone()[0],
                "user_version": self._conn.execute("PRAGMA user_version;").fetchone()[0],
            }

    def _run_write_tx(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        with self._lock:
            dispatch = getattr(_ACTIVE_DISPATCH_TLS, "current", None)

            def _ensure_dispatch_active() -> None:
                if dispatch is not None:
                    with dispatch.lock:
                        if dispatch.aborted or dispatch.expired:
                            raise _StaleDispatchAbortedError()

            _ensure_dispatch_active()
            self._ensure_open_locked()
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                _ensure_dispatch_active()
                result = fn(self._conn)
                _ensure_dispatch_active()
                self._conn.execute("COMMIT;")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK;")
                raise
            return result

    def _upsert_translations_in_tx(
        self,
        conn: sqlite3.Connection,
        entries: Sequence[CacheEntry],
        *,
        allow_overwrite_human: bool,
    ) -> int:
        deduped = _dedup_translation_batch(entries, allow_overwrite_human)
        if not deduped:
            return 0

        now = _utc_now_iso()
        rows = [
            (
                e.cache_key,
                e.source_hash,
                e.context_bucket,
                e.speaker_id,
                e.mode,
                e.provider,
                e.model_id,
                e.source_text,
                e.translated_text,
                e.origin,
                json.dumps(list(e.qa_flags), ensure_ascii=False),
                e.updated_at or now,
                e.source_lang,
            )
            for e in deduped
        ]
        sql = _UPSERT_UNCONDITIONAL_SQL if allow_overwrite_human else _UPSERT_GUARDED_SQL
        cursor = conn.executemany(sql, rows)
        return max(cursor.rowcount, 0)

    def upsert_translations(
        self,
        entries: Sequence[CacheEntry],
        *,
        allow_overwrite_human: bool = False,
    ) -> int:
        """Insert or update cached translations while protecting human_edit rows."""
        return int(
            self._run_write_tx(
                lambda conn: self._upsert_translations_in_tx(
                    conn, entries, allow_overwrite_human=allow_overwrite_human
                )
            )
        )

    def delete_translation(self, cache_key: str) -> bool:
        """Delete a single cached translation row by exact cache_key."""
        if not cache_key:
            return False

        def _delete(conn: sqlite3.Connection) -> bool:
            cursor = conn.execute(
                "DELETE FROM translations WHERE cache_key = ?;",
                (cache_key,),
            )
            return cursor.rowcount > 0

        return bool(self._run_write_tx(_delete))

    def _delete_translations_in_tx(
        self,
        conn: sqlite3.Connection,
        cache_keys: Sequence[str],
    ) -> int:
        unique_keys = [k for k in dict.fromkeys(cache_keys) if k]
        if not unique_keys:
            return 0
        deleted = 0
        for start in range(0, len(unique_keys), _SQLITE_SNAPSHOT_CHUNK_SIZE):
            chunk = unique_keys[start : start + _SQLITE_SNAPSHOT_CHUNK_SIZE]
            placeholders = ",".join("?" for _ in chunk)
            cursor = conn.execute(
                f"DELETE FROM translations WHERE cache_key IN ({placeholders});",
                chunk,
            )
            deleted += max(cursor.rowcount, 0)
        return deleted

    def delete_translations(self, cache_keys: Sequence[str]) -> int:
        """Delete cached translation rows by cache_key in parameter-limit-safe chunks."""
        unique_keys = [k for k in dict.fromkeys(cache_keys) if k]
        if not unique_keys:
            return 0

        return int(
            self._run_write_tx(lambda conn: self._delete_translations_in_tx(conn, unique_keys))
        )

    def apply_translation_batch(
        self,
        *,
        delete_keys: Sequence[str] = (),
        upsert_entries: Sequence[CacheEntry] = (),
        allow_overwrite_human: bool = True,
    ) -> tuple[int, int]:
        """Atomically apply deletes and upserts in a single SQLite write transaction."""
        if not delete_keys and not upsert_entries:
            return 0, 0

        def _apply(conn: sqlite3.Connection) -> tuple[int, int]:
            deleted = self._delete_translations_in_tx(conn, delete_keys) if delete_keys else 0
            upserted = (
                self._upsert_translations_in_tx(
                    conn,
                    upsert_entries,
                    allow_overwrite_human=allow_overwrite_human,
                )
                if upsert_entries
                else 0
            )
            return deleted, upserted

        return self._run_write_tx(_apply)

    def get_translation(self, cache_key: str) -> CacheEntry | None:
        """Fetch one cached translation by composite cache_key."""
        with self._lock:
            self._ensure_open_locked()
            row = self._conn.execute(
                "SELECT * FROM translations WHERE cache_key = ?;",
                (cache_key,),
            ).fetchone()
            return _row_to_cache_entry(row) if row is not None else None

    def get_translations_batch(self, cache_keys: Sequence[str]) -> dict[str, CacheEntry]:
        """Fetch cached translations in SQLite parameter-limit-safe chunks."""
        unique_keys = list(dict.fromkeys(cache_keys))
        if not unique_keys:
            return {}
        results: dict[str, CacheEntry] = {}
        with self._lock:
            self._ensure_open_locked()
            for start in range(0, len(unique_keys), _SQLITE_MAX_PARAMS):
                chunk = unique_keys[start : start + _SQLITE_MAX_PARAMS]
                placeholders = ",".join("?" for _ in chunk)
                for row in self._conn.execute(
                    f"SELECT * FROM translations WHERE cache_key IN ({placeholders});",
                    chunk,
                ):
                    results[row["cache_key"]] = _row_to_cache_entry(row)
        return results

    def lookup_human_tm(
        self,
        source_hash: str,
        context_bucket: str,
        source_lang: str | None = None,
    ) -> CacheEntry | None:
        """Look up latest human_edit translation across runs for source_hash + bucket."""
        with self._lock:
            self._ensure_open_locked()
            if source_lang is None:
                row = self._conn.execute(
                    """
                    SELECT * FROM translations
                    WHERE source_hash = ? AND context_bucket = ? AND +origin = 'human_edit'
                      AND model_id NOT IN ('editor', 'xlsx_unit')
                    ORDER BY updated_at DESC, rowid DESC
                    LIMIT 1;
                    """,
                    (source_hash, context_bucket),
                ).fetchone()
            else:
                row = self._conn.execute(
                    """
                    SELECT * FROM translations
                    WHERE source_hash = ? AND context_bucket = ? AND +origin = 'human_edit'
                      AND model_id NOT IN ('editor', 'xlsx_unit')
                      AND source_lang = ?
                    ORDER BY updated_at DESC, rowid DESC
                    LIMIT 1;
                    """,
                    (source_hash, context_bucket, source_lang),
                ).fetchone()
            return _row_to_cache_entry(row) if row is not None else None

    def _lookup_human_tm_batch_locked(
        self,
        keys: Sequence[tuple[str, str]],
        source_lang: str | None = None,
    ) -> dict[tuple[str, str], CacheEntry]:
        unique_keys = list(dict.fromkeys(keys))
        if not unique_keys:
            return {}
        wanted = set(unique_keys)
        unique_hashes = list(dict.fromkeys(source_hash for source_hash, _ in unique_keys))
        results: dict[tuple[str, str], CacheEntry] = {}
        best_rank: dict[tuple[str, str], tuple[str, int]] = {}
        lang_clause = " AND source_lang = ?" if source_lang is not None else ""
        for start in range(0, len(unique_hashes), _SQLITE_SNAPSHOT_CHUNK_SIZE):
            chunk = unique_hashes[start : start + _SQLITE_SNAPSHOT_CHUNK_SIZE]
            placeholders = ",".join("?" for _ in chunk)
            params: list[Any] = list(chunk)
            if source_lang is not None:
                params.append(source_lang)
            cursor = self._conn.execute(
                # Unary + avoids scanning all human_edit rows via idx_translations_human_edits.
                f"""
                SELECT *, rowid AS _rowid FROM translations
                WHERE source_hash IN ({placeholders}) AND +origin = 'human_edit'
                  AND model_id NOT IN ('editor', 'xlsx_unit'){lang_clause};
                """,
                params,
            )
            for row in cursor:
                key = (row["source_hash"], row["context_bucket"])
                if key not in wanted:
                    continue
                rank = (row["updated_at"], int(row["_rowid"]))
                prev_rank = best_rank.get(key)
                if prev_rank is None or rank > prev_rank:
                    best_rank[key] = rank
                    results[key] = _row_to_cache_entry(row)
        return results

    def lookup_human_tm_batch(
        self,
        keys: Sequence[tuple[str, str]],
        source_lang: str | None = None,
    ) -> dict[tuple[str, str], CacheEntry]:
        """Look up latest human_edit translations across runs for `(source_hash, bucket)` pairs."""
        with self._lock:
            self._ensure_open_locked()
            return self._lookup_human_tm_batch_locked(keys, source_lang=source_lang)

    @staticmethod
    def _escape_like_pattern(raw: str) -> str:
        return raw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    @staticmethod
    def _fts5_trigram_phrase(raw: str) -> str:
        return '"' + raw.replace('"', '""') + '"'

    @classmethod
    def _fts5_trigram_or_query(cls, raw: str, *, max_tokens: int = 12) -> str:
        """Build a bounded safe FTS5 OR query for trigram fuzzy recall."""
        tokens: list[str] = []
        seen: set[str] = set()
        for word in re.findall(r"\w+", raw, flags=re.UNICODE):
            if len(word) < 3:
                continue
            key = word.casefold()
            if key in seen:
                continue
            seen.add(key)
            tokens.append(word)
            if len(tokens) >= max_tokens:
                break
        if not tokens:
            compact = re.sub(r"\s+", "", raw)
            if len(compact) >= 3:
                for idx in range(len(compact) - 2):
                    tri = compact[idx : idx + 3]
                    key = tri.casefold()
                    if key in seen:
                        continue
                    seen.add(key)
                    tokens.append(tri)
                    if len(tokens) >= max_tokens:
                        break
        if not tokens:
            tokens = [raw]
        return " OR ".join(cls._fts5_trigram_phrase(tok) for tok in tokens)

    def search_tm_fuzzy(
        self,
        query: str,
        *,
        source_lang: str | None = None,
        limit: int = 10,
        score_cutoff: int = 70,
    ) -> list[tuple[CacheEntry, float]]:
        """Search translations using FTS5 trigram (>=3 chars) or LIKE (<3 chars) + RapidFuzz."""
        cleaned = (query or "").strip()
        eff_limit = max(1, int(limit))
        eff_cutoff = max(0, min(100, int(score_cutoff)))
        if not cleaned:
            return []

        from rapidfuzz import fuzz, process

        lang_clause = " AND t.source_lang = ?" if source_lang is not None else ""
        with self._lock:
            self._ensure_open_locked()
            if len(cleaned) < 3:
                like_val = f"%{self._escape_like_pattern(cleaned)}%"
                params: list[Any] = [like_val, like_val]
                if source_lang is not None:
                    params.append(source_lang)
                params.append(max(200, eff_limit * 10))
                rows = self._conn.execute(
                    f"""
                    SELECT t.* FROM translations t
                    WHERE (t.source_text LIKE ? ESCAPE '\\' OR t.translated_text LIKE ? ESCAPE '\\')
                    {lang_clause}
                    ORDER BY t.origin = 'human_edit' DESC, t.updated_at DESC
                    LIMIT ?;
                    """,
                    params,
                ).fetchall()
            else:
                fts_q = self._fts5_trigram_or_query(cleaned)
                params = [fts_q]
                if source_lang is not None:
                    params.append(source_lang)
                params.append(max(200, eff_limit * 10))
                rows = self._conn.execute(
                    f"""
                    SELECT t.* FROM translations_fts f
                    JOIN translations t ON t.rowid = f.rowid
                    WHERE translations_fts MATCH ?{lang_clause}
                    ORDER BY bm25(translations_fts)
                    LIMIT ?;
                    """,
                    params,
                ).fetchall()

        if not rows:
            return []
        entries_by_key = {row["cache_key"]: _row_to_cache_entry(row) for row in rows}
        choices = {
            ck: f"{entry.source_text} {entry.translated_text}"
            for ck, entry in entries_by_key.items()
        }
        ranked = process.extract(
            cleaned,
            choices,
            scorer=fuzz.partial_ratio if len(cleaned) < 3 else fuzz.WRatio,
            limit=eff_limit,
            score_cutoff=eff_cutoff,
            workers=1,
        )
        return [(entries_by_key[ck], float(score)) for _match, score, ck in ranked]

    def query_editor_units_page(
        self,
        job_id: str,
        *,
        file: str | None = None,
        status: str = "all",
        flag: str | None = None,
        q: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Filter, search (FTS5 >=3 / LIKE <3), and paginate editor units directly in SQLite."""
        eff_limit = max(1, min(500, int(limit)))
        eff_offset = max(0, int(offset))
        where: list[str] = ["p.job_id = ?"]
        params: list[Any] = [job_id]
        join_fts = False

        if file:
            where.append("p.file_name = ?")
            params.append(file)
        if status == "edited":
            where.append("t.origin = 'human_edit'")
        elif status == "quarantined":
            where.append("p.status = 'quarantined'")
        elif status == "translated":
            where.append("p.status != 'quarantined' AND t.translated_text != ''")
        elif status == "flagged":
            where.append("t.qa_flags IS NOT NULL AND t.qa_flags != '[]'")
        elif status == "skipped":
            where.append("p.status = 'skipped'")

        if flag == "__any__":
            where.append("t.qa_flags IS NOT NULL AND t.qa_flags != '[]'")
        elif flag == "__none__":
            where.append("(t.qa_flags IS NULL OR t.qa_flags = '[]')")
        elif flag and not flag.startswith("__"):
            flag_like = f'%"{self._escape_like_pattern(flag)}"%'
            where.append("t.qa_flags LIKE ? ESCAPE '\\'")
            params.append(flag_like)

        q_clean = (q or "").strip()
        fts_query_param: str | None = None
        if q_clean:
            if len(q_clean) >= 3:
                join_fts = True
                fts_query_param = self._fts5_trigram_phrase(q_clean)
            else:
                q_like = f"%{self._escape_like_pattern(q_clean)}%"
                where.append(
                    "(t.source_text LIKE ? ESCAPE '\\' OR t.translated_text LIKE ? ESCAPE '\\' "
                    "OR t.speaker_id LIKE ? ESCAPE '\\' OR p.unit_id LIKE ? ESCAPE '\\')"
                )
                params.extend([q_like, q_like, q_like, q_like])

        fts_cte_sql = (
            "WITH fts_hits AS MATERIALIZED ("
            "SELECT rowid FROM translations_fts WHERE translations_fts MATCH ?"
            ") "
            if join_fts
            else ""
        )
        fts_join_sql = "JOIN fts_hits f ON f.rowid = t.rowid" if join_fts else ""
        query_params = [fts_query_param, *params] if fts_query_param is not None else params
        where_sql = " AND ".join(where)
        with self._lock:
            self._ensure_open_locked()
            total = int(
                self._conn.execute(
                    f"""
                    {fts_cte_sql}SELECT COUNT(*) FROM job_unit_progress p
                    JOIN translations t ON t.cache_key = p.cache_key
                    {fts_join_sql}
                    WHERE {where_sql};
                    """,
                    query_params,
                ).fetchone()[0]
            )
            rows = self._conn.execute(
                f"""
                {fts_cte_sql}SELECT
                    p.unit_id, p.file_name, p.cache_key, p.status AS prog_status,
                    t.source_text, t.translated_text, t.origin, t.qa_flags,
                    t.speaker_id, t.context_bucket, t.provider, t.model_id, t.source_lang
                FROM job_unit_progress p
                JOIN translations t ON t.cache_key = p.cache_key
                {fts_join_sql}
                WHERE {where_sql}
                ORDER BY p.rowid ASC
                LIMIT ? OFFSET ?;
                """,
                [*query_params, eff_limit, eff_offset],
            ).fetchall()
        return [dict(r) for r in rows], total

    def _editor_index_table_exists_locked(self) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'editor_unit_index';"
        ).fetchone()
        return row is not None

    def _ensure_editor_unit_index_locked(self) -> None:
        """Lazily create `editor_unit_index` without altering SCHEMA_USER_VERSION or __init__."""
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS editor_unit_index (
                job_id TEXT NOT NULL,
                unit_id TEXT NOT NULL,
                unit_index INTEGER NOT NULL,
                file_name TEXT NOT NULL,
                location TEXT NOT NULL,
                bucket TEXT NOT NULL,
                speaker TEXT NOT NULL,
                source_text TEXT NOT NULL,
                translated_text TEXT NOT NULL,
                machine_text TEXT NOT NULL,
                base_text TEXT NOT NULL,
                origin TEXT NOT NULL,
                status TEXT NOT NULL,
                source_tier TEXT NOT NULL,
                base_tier TEXT NOT NULL,
                is_edited INTEGER NOT NULL DEFAULT 0,
                is_quarantined INTEGER NOT NULL DEFAULT 0,
                has_unit_override INTEGER NOT NULL DEFAULT 0,
                qa_flags TEXT NOT NULL DEFAULT '[]',
                qa_severity TEXT NOT NULL DEFAULT '',
                line_count INTEGER NOT NULL DEFAULT 0,
                line_overflow INTEGER NOT NULL DEFAULT 0,
                quarantine_reason TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (job_id, unit_id)
            );
            """
        )
        self._conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_editor_unit_index_job_file_status
                ON editor_unit_index (job_id, file_name, status, unit_index);
            """
        )
        self._conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_editor_unit_index_job_order
                ON editor_unit_index (job_id, unit_index);
            """
        )

    def has_editor_unit_index(self, job_id: str) -> bool:
        """Return True when materialized index rows exist for `job_id` (zero DDL)."""
        with self._lock:
            self._ensure_open_locked()
            if not self._editor_index_table_exists_locked():
                return False
            row = self._conn.execute(
                "SELECT 1 FROM editor_unit_index WHERE job_id = ? LIMIT 1;",
                (job_id,),
            ).fetchone()
            return row is not None

    def clear_editor_unit_index(self, job_id: str | None = None) -> None:
        """Clear materialized editor index rows without creating the table if absent."""
        with self._lock:
            self._ensure_open_locked()
            if not self._editor_index_table_exists_locked():
                return

        def _clear(conn: sqlite3.Connection) -> None:
            if job_id is None:
                conn.execute("DELETE FROM editor_unit_index;")
            else:
                conn.execute("DELETE FROM editor_unit_index WHERE job_id = ?;", (job_id,))

        self._run_write_tx(_clear)

    def replace_editor_unit_index(
        self,
        job_id: str,
        rows: Sequence[Mapping[str, Any]],
    ) -> None:
        """Atomically replace materialized editor index rows for `job_id`."""
        insert_sql = """
            INSERT INTO editor_unit_index (
                job_id, unit_id, unit_index, file_name, location, bucket, speaker,
                source_text, translated_text, machine_text, base_text, origin, status,
                source_tier, base_tier, is_edited, is_quarantined, has_unit_override,
                qa_flags, qa_severity, line_count, line_overflow, quarantine_reason
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
            );
        """
        payload = [
            (
                job_id,
                str(r["unit_id"]),
                int(r["unit_index"]),
                str(r["file_name"]),
                str(r["location"]),
                str(r["bucket"]),
                str(r["speaker"]),
                str(r["source_text"]),
                str(r["translated_text"]),
                str(r["machine_text"]),
                str(r["base_text"]),
                str(r["origin"]),
                str(r["status"]),
                str(r["source_tier"]),
                str(r["base_tier"]),
                1 if r.get("is_edited") else 0,
                1 if r.get("is_quarantined") else 0,
                1 if r.get("has_unit_override") else 0,
                json.dumps(list(r.get("qa_flags") or ()), ensure_ascii=False),
                str(r.get("qa_severity") or ""),
                int(r.get("line_count") or 0),
                1 if r.get("line_overflow") else 0,
                str(r.get("quarantine_reason") or ""),
            )
            for r in rows
        ]

        def _replace(conn: sqlite3.Connection) -> None:
            self._ensure_editor_unit_index_locked()
            conn.execute("DELETE FROM editor_unit_index WHERE job_id = ?;", (job_id,))
            if payload:
                conn.executemany(insert_sql, payload)

        self._run_write_tx(_replace)

    def upsert_editor_unit_index_row(
        self,
        job_id: str,
        row: Mapping[str, Any],
    ) -> None:
        """Incrementally update a single materialized editor index row."""
        upsert_sql = """
            INSERT OR REPLACE INTO editor_unit_index (
                job_id, unit_id, unit_index, file_name, location, bucket, speaker,
                source_text, translated_text, machine_text, base_text, origin, status,
                source_tier, base_tier, is_edited, is_quarantined, has_unit_override,
                qa_flags, qa_severity, line_count, line_overflow, quarantine_reason
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
            );
        """
        values = (
            job_id,
            str(row["unit_id"]),
            int(row["unit_index"]),
            str(row["file_name"]),
            str(row["location"]),
            str(row["bucket"]),
            str(row["speaker"]),
            str(row["source_text"]),
            str(row["translated_text"]),
            str(row["machine_text"]),
            str(row["base_text"]),
            str(row["origin"]),
            str(row["status"]),
            str(row["source_tier"]),
            str(row["base_tier"]),
            1 if row.get("is_edited") else 0,
            1 if row.get("is_quarantined") else 0,
            1 if row.get("has_unit_override") else 0,
            json.dumps(list(row.get("qa_flags") or ()), ensure_ascii=False),
            str(row.get("qa_severity") or ""),
            int(row.get("line_count") or 0),
            1 if row.get("line_overflow") else 0,
            str(row.get("quarantine_reason") or ""),
        )

        def _upsert(conn: sqlite3.Connection) -> None:
            self._ensure_editor_unit_index_locked()
            conn.execute(upsert_sql, values)

        self._run_write_tx(_upsert)

    def query_editor_index_page(
        self,
        job_id: str,
        *,
        file: str | None = None,
        status: str = "all",
        flag: str | None = None,
        q: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Filter, search, aggregate, and paginate from materialized `editor_unit_index`."""
        eff_limit = max(1, min(500, int(limit)))
        eff_offset = max(0, int(offset))
        where: list[str] = ["job_id = ?"]
        params: list[Any] = [job_id]

        if file:
            where.append("file_name = ?")
            params.append(file)
        if flag == "__any__":
            where.append("qa_flags != '[]'")
        elif flag == "__none__":
            where.append("qa_flags = '[]'")
        elif flag == "__high__":
            where.append("qa_flags != '[]' AND qa_severity = 'high'")
        elif flag == "__medium__":
            where.append("qa_flags != '[]' AND qa_severity = 'medium'")
        elif flag == "__low__":
            where.append("qa_flags != '[]' AND qa_severity = 'low'")
        elif flag:
            flag_like = f'%"{self._escape_like_pattern(flag)}"%'
            where.append("qa_flags LIKE ? ESCAPE '\\'")
            params.append(flag_like)

        if status != "all":
            if status == "edited":
                where.append("is_edited = 1")
            elif status == "flagged":
                where.append("qa_flags != '[]'")
            elif status == "quarantined":
                where.append("is_quarantined = 1")
            elif status == "translated":
                where.append("is_quarantined = 0 AND translated_text != ''")
            elif status == "unchanged":
                where.append("status = 'unchanged'")
            elif status == "skipped":
                where.append("status = 'skipped'")

        q_clean = (q or "").strip()
        if q_clean:
            q_like = f"%{self._escape_like_pattern(q_clean.casefold())}%"
            where.append(
                "(casefold(source_text) LIKE ? ESCAPE '\\' "
                "OR casefold(translated_text) LIKE ? ESCAPE '\\' "
                "OR casefold(speaker) LIKE ? ESCAPE '\\' "
                "OR casefold(location) LIKE ? ESCAPE '\\')"
            )
            params.extend([q_like, q_like, q_like, q_like])

        where_sql = " AND ".join(where)
        with self._lock:
            self._ensure_open_locked()
            total_filtered = int(
                self._conn.execute(
                    f"SELECT COUNT(*) FROM editor_unit_index WHERE {where_sql};",
                    params,
                ).fetchone()[0]
            )
            page_rows = [
                dict(r)
                for r in self._conn.execute(
                    f"""
                    SELECT * FROM editor_unit_index
                    WHERE {where_sql}
                    ORDER BY unit_index ASC
                    LIMIT ? OFFSET ?;
                    """,
                    [*params, eff_limit, eff_offset],
                ).fetchall()
            ]
            file_rows = self._conn.execute(
                """
                SELECT
                    file_name,
                    COUNT(*) AS total,
                    SUM(
                        CASE WHEN is_quarantined = 0 AND translated_text != ''
                        THEN 1 ELSE 0 END
                    ) AS translated,
                    SUM(is_edited) AS edited,
                    SUM(CASE WHEN qa_flags != '[]' THEN 1 ELSE 0 END) AS flagged,
                    SUM(is_quarantined) AS quarantined,
                    SUM(
                        CASE WHEN qa_flags != '[]' AND qa_severity = 'high'
                        THEN 1 ELSE 0 END
                    ) AS qa_high_count,
                    SUM(
                        CASE WHEN qa_flags != '[]' AND qa_severity = 'medium'
                        THEN 1 ELSE 0 END
                    ) AS qa_medium_count,
                    SUM(
                        CASE WHEN qa_flags != '[]' AND qa_severity = 'low'
                        THEN 1 ELSE 0 END
                    ) AS qa_low_count
                FROM editor_unit_index
                WHERE job_id = ?
                GROUP BY file_name
                ORDER BY MIN(unit_index) ASC;
                """,
                (job_id,),
            ).fetchall()
            flag_rows = self._conn.execute(
                "SELECT qa_flags FROM editor_unit_index WHERE job_id = ? AND qa_flags != '[]';",
                (job_id,),
            ).fetchall()

        qa_flag_counts: dict[str, int] = {}
        for fr in flag_rows:
            try:
                parsed_flags = json.loads(fr["qa_flags"])
            except (TypeError, ValueError):
                continue
            if isinstance(parsed_flags, list):
                for code in parsed_flags:
                    if isinstance(code, str) and code:
                        qa_flag_counts[code] = qa_flag_counts.get(code, 0) + 1

        file_stats: list[dict[str, Any]] = []
        g_total = g_translated = g_edited = g_flagged = g_quarantined = 0
        g_high = g_medium = g_low = 0
        for fr in file_rows:
            entry = {
                "file_name": str(fr["file_name"]),
                "total": int(fr["total"] or 0),
                "translated": int(fr["translated"] or 0),
                "edited": int(fr["edited"] or 0),
                "flagged": int(fr["flagged"] or 0),
                "quarantined": int(fr["quarantined"] or 0),
                "qa_high_count": int(fr["qa_high_count"] or 0),
                "qa_medium_count": int(fr["qa_medium_count"] or 0),
                "qa_low_count": int(fr["qa_low_count"] or 0),
            }
            file_stats.append(entry)
            g_total += entry["total"]
            g_translated += entry["translated"]
            g_edited += entry["edited"]
            g_flagged += entry["flagged"]
            g_quarantined += entry["quarantined"]
            g_high += entry["qa_high_count"]
            g_medium += entry["qa_medium_count"]
            g_low += entry["qa_low_count"]

        return {
            "rows": page_rows,
            "total_filtered": total_filtered,
            "file_stats": file_stats,
            "qa_flag_counts": qa_flag_counts,
            "summary": {
                "total": g_total,
                "translated": g_translated,
                "edited": g_edited,
                "flagged": g_flagged,
                "quarantined": g_quarantined,
                "qa_high_count": g_high,
                "qa_medium_count": g_medium,
                "qa_low_count": g_low,
            },
        }

    def lookup_non_human_texts_batch(
        self,
        keys: Sequence[tuple[str, str]],
        source_lang: str | None = None,
    ) -> dict[tuple[str, str], set[str]]:
        """Look up non-human translated strings only for requested `(source_hash, bucket)` pairs."""
        unique_keys = list(dict.fromkeys(keys))
        if not unique_keys:
            return {}
        wanted = set(unique_keys)
        unique_hashes = list(dict.fromkeys(source_hash for source_hash, _ in unique_keys))
        out: dict[tuple[str, str], set[str]] = {}
        lang_clause = " AND source_lang = ?" if source_lang is not None else ""
        with self._lock:
            self._ensure_open_locked()
            for start in range(0, len(unique_hashes), _SQLITE_SNAPSHOT_CHUNK_SIZE):
                chunk = unique_hashes[start : start + _SQLITE_SNAPSHOT_CHUNK_SIZE]
                placeholders = ",".join("?" for _ in chunk)
                params: list[Any] = list(chunk)
                if source_lang is not None:
                    params.append(source_lang)
                cursor = self._conn.execute(
                    f"""
                    SELECT source_hash, context_bucket, translated_text FROM translations
                    WHERE source_hash IN ({placeholders}) AND +origin != 'human_edit'{lang_clause};
                    """,
                    params,
                )
                for row in cursor:
                    key = (row["source_hash"], row["context_bucket"])
                    if key in wanted:
                        out.setdefault(key, set()).add(row["translated_text"])
        return out

    def load_resolution_snapshot(
        self,
        job_id: str | None,
        lookup_keys: Sequence[str],
        *,
        tm_keys: Sequence[tuple[str, str]] = (),
        repair_keys: Sequence[tuple[str, str]] = (),
        source_lang: str | None = None,
        unit_ids: Sequence[str] | None = None,
    ) -> ResolutionSnapshot:
        """Read progress, translations, human TM, and accepted repairs in one WAL snapshot."""
        with self._lock:
            self._ensure_open_locked()
            self._conn.execute("BEGIN DEFERRED;")
            try:
                progress_map: dict[str, UnitProgressRecord] = {}
                if job_id is not None:
                    if unit_ids is not None:
                        uniq_uids = [uid for uid in dict.fromkeys(unit_ids) if uid]
                        for start in range(0, len(uniq_uids), _SQLITE_SNAPSHOT_CHUNK_SIZE):
                            chunk = uniq_uids[start : start + _SQLITE_SNAPSHOT_CHUNK_SIZE]
                            placeholders = ",".join("?" for _ in chunk)
                            rows = self._conn.execute(
                                f"""
                                SELECT * FROM job_unit_progress
                                WHERE job_id = ? AND unit_id IN ({placeholders});
                                """,
                                [job_id, *chunk],
                            ).fetchall()
                            for row in rows:
                                rec = _row_to_progress_record(row)
                                progress_map[rec.unit_id] = rec
                    else:
                        rows = self._conn.execute(
                            "SELECT * FROM job_unit_progress WHERE job_id = ? ORDER BY rowid ASC;",
                            (job_id,),
                        ).fetchall()
                        for row in rows:
                            rec = _row_to_progress_record(row)
                            progress_map[rec.unit_id] = rec

                all_keys = list(
                    dict.fromkeys(
                        [
                            *(k for k in lookup_keys if k),
                            *(rec.cache_key for rec in progress_map.values() if rec.cache_key),
                        ]
                    )
                )
                entries: dict[str, CacheEntry] = {}
                for start in range(0, len(all_keys), _SQLITE_SNAPSHOT_CHUNK_SIZE):
                    chunk = all_keys[start : start + _SQLITE_SNAPSHOT_CHUNK_SIZE]
                    placeholders = ",".join("?" for _ in chunk)
                    for row in self._conn.execute(
                        f"SELECT * FROM translations WHERE cache_key IN ({placeholders});",
                        chunk,
                    ):
                        entries[row["cache_key"]] = _row_to_cache_entry(row)

                has_human_edits = (
                    bool(tm_keys)
                    and self._conn.execute(
                        "SELECT 1 FROM translations WHERE origin = 'human_edit' LIMIT 1;"
                    ).fetchone()
                    is not None
                )
                human_tm = (
                    self._lookup_human_tm_batch_locked(tm_keys, source_lang=source_lang)
                    if has_human_edits
                    else {}
                )

                repairs: dict[tuple[str, str], UnitRepairRecord] = {}
                if job_id is not None and repair_keys:
                    eff_lang = source_lang or "en"
                    has_repairs = (
                        self._conn.execute(
                            """
                            SELECT 1 FROM unit_repairs
                            WHERE job_id = ? AND source_lang = ?
                            LIMIT 1;
                            """,
                            (job_id, eff_lang),
                        ).fetchone()
                        is not None
                    )
                    if has_repairs:
                        uniq_repairs = list(dict.fromkeys(repair_keys))
                        repair_chunk = min(
                            _REPAIR_BATCH_CHUNK_SIZE, _SQLITE_SNAPSHOT_CHUNK_SIZE // 2
                        )
                        for start in range(0, len(uniq_repairs), repair_chunk):
                            chunk = uniq_repairs[start : start + repair_chunk]
                            values_clause = ", ".join("(?, ?)" for _ in chunk)
                            flat_params: list[Any] = [job_id, eff_lang]
                            for uid, shash in chunk:
                                flat_params.append(uid)
                                flat_params.append(shash)
                            for row in self._conn.execute(
                                f"""
                                SELECT * FROM unit_repairs
                                WHERE job_id = ? AND source_lang = ?
                                  AND (unit_id, source_hash) IN (VALUES {values_clause});
                                """,
                                flat_params,
                            ):
                                rec = _row_to_unit_repair_record(row)
                                repairs[(rec.unit_id, rec.source_hash)] = rec

                self._conn.execute("COMMIT;")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK;")
                raise
            return ResolutionSnapshot(
                progress_map=progress_map,
                entries=entries,
                human_tm=human_tm,
                repairs=repairs,
            )

    @staticmethod
    def _serialize_job_config(config: Mapping[str, Any] | str) -> str:
        if isinstance(config, str):
            stripped = config.strip()
            if not stripped:
                parsed_config: dict[str, Any] = {}
            else:
                decoded = json.loads(stripped)
                if not isinstance(decoded, dict):
                    raise ValueError("Job config JSON string must decode to an object")
                parsed_config = decoded
        else:
            parsed_config = dict(config)

        assert_no_secrets(parsed_config, field_path="config")
        return json.dumps(
            parsed_config,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )

    def create_job(
        self,
        job_id: str,
        project_root: str | Path,
        mode: str,
        provider: str,
        model_id: str,
        config: Mapping[str, Any] | str = "",
        *,
        status: str = "running",
        total_units: int = 0,
    ) -> JobRecord:
        """Persist a new translation job after verifying config contains no secrets."""
        config_json = self._serialize_job_config(config)

        now = _utc_now_iso()
        record = JobRecord(
            job_id=job_id,
            project_root=str(project_root),
            mode=mode,
            provider=provider,
            model_id=model_id,
            status=status,
            config_json=config_json,
            total_units=total_units,
            completed_units=0,
            created_at=now,
            updated_at=now,
        )

        def write_job(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT INTO jobs (
                    job_id, project_root, mode, provider, model_id,
                    status, config_json, total_units, completed_units,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    record.job_id,
                    record.project_root,
                    record.mode,
                    record.provider,
                    record.model_id,
                    record.status,
                    record.config_json,
                    record.total_units,
                    record.completed_units,
                    record.created_at,
                    record.updated_at,
                ),
            )

        self._run_write_tx(write_job)
        return record

    def _sync_completed_units(
        self,
        conn: sqlite3.Connection,
        job_ids: Sequence[str],
        now: str,
    ) -> None:
        unique_ids = list(dict.fromkeys(job_ids))
        if not unique_ids:
            return
        chunk_size = _SQLITE_MAX_PARAMS - 1
        for start in range(0, len(unique_ids), chunk_size):
            chunk = unique_ids[start : start + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            conn.execute(
                f"""
                UPDATE jobs
                SET completed_units = (
                    SELECT COUNT(*) FROM job_unit_progress
                    WHERE job_unit_progress.job_id = jobs.job_id
                      AND status IN ('translated', 'quarantined', 'skipped')
                ),
                updated_at = ?
                WHERE job_id IN ({placeholders});
                """,
                [now, *chunk],
            )

    def register_job_units(
        self,
        job_id: str,
        units: Sequence[UnitProgressRecord],
    ) -> None:
        """Register initial units idempotently without overwriting completed rows."""
        if not units:
            return
        for u in units:
            if u.job_id != job_id:
                raise ValueError(
                    f"Unit {u.unit_id!r} belongs to job {u.job_id!r}, expected {job_id!r}"
                )

        now = _utc_now_iso()
        rows = [
            (
                job_id,
                u.unit_id,
                u.file_name,
                u.cache_key,
                u.status,
                u.error_detail,
                u.updated_at or now,
            )
            for u in units
        ]

        def write_units(conn: sqlite3.Connection) -> None:
            conn.executemany(
                """
                INSERT INTO job_unit_progress (
                    job_id, unit_id, file_name, cache_key, status, error_detail, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id, unit_id) DO NOTHING;
                """,
                rows,
            )
            if any(u.status != "pending" for u in units):
                self._sync_completed_units(conn, (job_id,), now)

        self._run_write_tx(write_units)

    def _mark_unit_progress_in_tx(
        self,
        conn: sqlite3.Connection,
        updates: Sequence[UnitProgressRecord],
    ) -> None:
        if not updates:
            return
        now = _utc_now_iso()
        # Deduplicate per (job_id, unit_id) with last-write-wins so deltas never double-count.
        deduped_by_key: dict[tuple[str, str], UnitProgressRecord] = {}
        for u in updates:
            deduped_by_key[(u.job_id, u.unit_id)] = u
        deduped = list(deduped_by_key.values())

        by_job: dict[str, list[UnitProgressRecord]] = {}
        for u in deduped:
            by_job.setdefault(u.job_id, []).append(u)

        deltas: dict[str, int] = {}
        read_chunk_size = _SQLITE_MAX_PARAMS - 1
        for job_id, job_updates in by_job.items():
            prev_status_by_uid: dict[str, str] = {}
            unit_ids = [u.unit_id for u in job_updates]
            for start in range(0, len(unit_ids), read_chunk_size):
                chunk = unit_ids[start : start + read_chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                for row in conn.execute(
                    f"""
                    SELECT unit_id, status FROM job_unit_progress
                    WHERE job_id = ? AND unit_id IN ({placeholders});
                    """,
                    [job_id, *chunk],
                ):
                    prev_status_by_uid[str(row[0])] = str(row[1])
            delta = 0
            for u in job_updates:
                was_done = prev_status_by_uid.get(u.unit_id) in _DONE_PROGRESS_STATUSES
                is_done = u.status in _DONE_PROGRESS_STATUSES
                if is_done and not was_done:
                    delta += 1
                elif was_done and not is_done:
                    delta -= 1
            deltas[job_id] = delta

        rows = [
            (
                u.job_id,
                u.unit_id,
                u.file_name,
                u.cache_key,
                u.status,
                u.error_detail,
                u.updated_at or now,
            )
            for u in deduped
        ]
        conn.executemany(
            """
            INSERT INTO job_unit_progress (
                job_id, unit_id, file_name, cache_key, status, error_detail, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_id, unit_id) DO UPDATE SET
                file_name = excluded.file_name,
                cache_key = excluded.cache_key,
                status = excluded.status,
                error_detail = excluded.error_detail,
                updated_at = excluded.updated_at;
            """,
            rows,
        )
        for job_id, delta in deltas.items():
            conn.execute(
                """
                UPDATE jobs
                SET completed_units = MAX(0, completed_units + ?),
                    updated_at = ?
                WHERE job_id = ?;
                """,
                (delta, now, job_id),
            )

    def mark_unit_progress(self, updates: Sequence[UnitProgressRecord]) -> None:
        """Update per-unit status and recompute job completed_units atomically."""
        self._run_write_tx(lambda conn: self._mark_unit_progress_in_tx(conn, updates))

    def _update_job_status_in_tx(
        self,
        conn: sqlite3.Connection,
        job_id: str,
        status: str,
    ) -> None:
        conn.execute(
            "UPDATE jobs SET status = ?, updated_at = ? WHERE job_id = ?;",
            (status, _utc_now_iso(), job_id),
        )

    def update_job_status(self, job_id: str, status: str) -> None:
        """Transition a translation job to a new lifecycle status."""
        self._run_write_tx(lambda conn: self._update_job_status_in_tx(conn, job_id, status))

    def recover_stale_running_jobs(
        self,
        work_dir: Path | None = None,
        *,
        project_root: Path | None = None,
        ignore_current_pid: bool = False,
    ) -> int:
        """Mark stale `'running'` jobs as `'paused'` when no live `.job.lock` holder exists."""
        check_dir = work_dir
        if check_dir is None and project_root is not None:
            from lokarpg._paths import resolve_game_work_dir

            check_dir = resolve_game_work_dir(project_root, validate=True)
        if check_dir is not None:
            lock_path = check_dir / ".job.lock"
            if project_root is not None:
                from lokarpg.web.security import assert_safe_workspace_path

                assert_safe_workspace_path(lock_path, project_root.resolve(), label=".job.lock")
            if _has_live_job_lock(lock_path, ignore_current_pid=ignore_current_pid):
                return 0
        now = _utc_now_iso()

        def _recover(conn: sqlite3.Connection) -> int:
            cur = conn.execute(
                "UPDATE jobs SET status = 'paused', updated_at = ? WHERE status = 'running';",
                (now,),
            )
            return int(cur.rowcount)

        return int(self._run_write_tx(_recover))

    def replace_job_units(
        self,
        job_id: str,
        units: Sequence[UnitProgressRecord],
        *,
        mode: str | None = None,
        provider: str | None = None,
        model_id: str | None = None,
        config: Mapping[str, Any] | str | None = None,
    ) -> None:
        """Atomically replace a job's unit progress rows without deleting the parent job row."""
        for u in units:
            if u.job_id != job_id:
                raise ValueError(
                    f"Unit {u.unit_id!r} belongs to job {u.job_id!r}, expected {job_id!r}"
                )
        config_json = self._serialize_job_config(config) if config is not None else None
        now = _utc_now_iso()
        rows = [
            (
                job_id,
                u.unit_id,
                u.file_name,
                u.cache_key,
                u.status,
                u.error_detail,
                u.updated_at or now,
            )
            for u in units
        ]

        new_unit_ids = {u.unit_id for u in units}
        new_source_lang: str | None = None
        if isinstance(config, Mapping):
            raw_lang = config.get("source_lang")
            if isinstance(raw_lang, str) and raw_lang.strip():
                new_source_lang = raw_lang.strip()
        elif isinstance(config, str) and config.strip():
            with suppress(ValueError, json.JSONDecodeError):
                parsed_cfg = json.loads(config)
                if isinstance(parsed_cfg, dict):
                    raw_lang = parsed_cfg.get("source_lang")
                    if isinstance(raw_lang, str) and raw_lang.strip():
                        new_source_lang = raw_lang.strip()

        def _replace(conn: sqlite3.Connection) -> None:
            exists = conn.execute(
                "SELECT config_json FROM jobs WHERE job_id = ?;",
                (job_id,),
            ).fetchone()
            if exists is None:
                raise ValueError(f"Job not found: {job_id}")
            eff_source_lang = new_source_lang
            if eff_source_lang is None and exists[0]:
                with suppress(ValueError, json.JSONDecodeError):
                    prev_cfg = json.loads(exists[0])
                    if isinstance(prev_cfg, dict):
                        raw_lang = prev_cfg.get("source_lang")
                        if isinstance(raw_lang, str) and raw_lang.strip():
                            eff_source_lang = raw_lang.strip()
            conn.execute("DELETE FROM job_unit_progress WHERE job_id = ?;", (job_id,))
            if rows:
                conn.executemany(
                    """
                    INSERT INTO job_unit_progress (
                        job_id, unit_id, file_name, cache_key, status, error_detail, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?);
                    """,
                    rows,
                )
            if not new_unit_ids:
                conn.execute("DELETE FROM unit_repairs WHERE job_id = ?;", (job_id,))
            else:
                if eff_source_lang is not None:
                    conn.execute(
                        "DELETE FROM unit_repairs WHERE job_id = ? AND source_lang != ?;",
                        (job_id, eff_source_lang),
                    )
                existing_repair_uids = {
                    row[0]
                    for row in conn.execute(
                        "SELECT DISTINCT unit_id FROM unit_repairs WHERE job_id = ?;",
                        (job_id,),
                    ).fetchall()
                }
                stale_repair_uids = existing_repair_uids - new_unit_ids
                if stale_repair_uids:
                    conn.executemany(
                        "DELETE FROM unit_repairs WHERE job_id = ? AND unit_id = ?;",
                        [(job_id, uid) for uid in stale_repair_uids],
                    )
            set_clauses = ["total_units = ?", "completed_units = 0", "updated_at = ?"]
            params: list[Any] = [len(rows), now]
            if mode is not None:
                set_clauses.append("mode = ?")
                params.append(mode)
            if provider is not None:
                set_clauses.append("provider = ?")
                params.append(provider)
            if model_id is not None:
                set_clauses.append("model_id = ?")
                params.append(model_id)
            if config_json is not None:
                set_clauses.append("config_json = ?")
                params.append(config_json)
            params.append(job_id)
            conn.execute(
                f"UPDATE jobs SET {', '.join(set_clauses)} WHERE job_id = ?;",
                params,
            )

        self._run_write_tx(_replace)

    def update_job_config(
        self,
        job_id: str,
        *,
        mode: str,
        provider: str,
        model_id: str,
        config: Mapping[str, Any],
    ) -> None:
        """Update job mode, provider, model_id, and sanitized canonical config_json."""
        config_json = self._serialize_job_config(config)

        def _update(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                UPDATE jobs
                SET mode = ?, provider = ?, model_id = ?, config_json = ?, updated_at = ?
                WHERE job_id = ?;
                """,
                (mode, provider, model_id, config_json, _utc_now_iso(), job_id),
            )

        self._run_write_tx(_update)

    def get_job(self, job_id: str) -> JobRecord | None:
        """Return persisted JobRecord if present."""
        with self._lock:
            self._ensure_open_locked()
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE job_id = ?;",
                (job_id,),
            ).fetchone()
            return _row_to_job_record(row) if row is not None else None

    def get_resumable_units(
        self,
        job_id: str,
        *,
        include_quarantined: bool = False,
    ) -> tuple[UnitProgressRecord, ...]:
        """Return pending (and optionally quarantined) units in original registration order."""
        where_status = (
            "status IN ('pending', 'quarantined')" if include_quarantined else "status = 'pending'"
        )
        with self._lock:
            self._ensure_open_locked()
            rows = self._conn.execute(
                f"""
                SELECT * FROM job_unit_progress
                WHERE job_id = ? AND {where_status}
                ORDER BY rowid ASC;
                """,
                (job_id,),
            ).fetchall()
            return tuple(_row_to_progress_record(r) for r in rows)

    def reset_quarantined_units(self, job_id: str) -> int:
        """Reset quarantined units back to pending and resync jobs.completed_units."""
        now = _utc_now_iso()

        def _reset(conn: sqlite3.Connection) -> int:
            cur = conn.execute(
                """
                UPDATE job_unit_progress
                SET status = 'pending', error_detail = NULL, updated_at = ?
                WHERE job_id = ? AND status = 'quarantined';
                """,
                (now, job_id),
            )
            reset_count = int(cur.rowcount)
            if reset_count > 0:
                done_count = int(
                    conn.execute(
                        """
                        SELECT COUNT(*) FROM job_unit_progress
                        WHERE job_id = ? AND status IN ('translated', 'skipped');
                        """,
                        (job_id,),
                    ).fetchone()[0]
                )
                conn.execute(
                    "UPDATE jobs SET completed_units = ?, updated_at = ? WHERE job_id = ?;",
                    (done_count, now, job_id),
                )
            return reset_count

        return int(self._run_write_tx(_reset))

    def list_job_progress(self, job_id: str) -> tuple[UnitProgressRecord, ...]:
        """Return all unit progress rows for a job in registration order."""
        with self._lock:
            self._ensure_open_locked()
            rows = self._conn.execute(
                """
                SELECT * FROM job_unit_progress
                WHERE job_id = ?
                ORDER BY rowid ASC;
                """,
                (job_id,),
            ).fetchall()
            return tuple(_row_to_progress_record(r) for r in rows)

    def reset_job_progress(
        self,
        job_id: str,
        *,
        unit_keys: Mapping[str, str] | None = None,
    ) -> int:
        """Reset all unit progress rows for a job to pending and optionally sync cache keys."""
        now = _utc_now_iso()

        def _reset(conn: sqlite3.Connection) -> int:
            cur = conn.execute(
                """
                UPDATE job_unit_progress
                SET status = 'pending', error_detail = NULL, updated_at = ?
                WHERE job_id = ?;
                """,
                (now, job_id),
            )
            if unit_keys:
                conn.executemany(
                    """
                    UPDATE job_unit_progress
                    SET cache_key = ?, updated_at = ?
                    WHERE job_id = ? AND unit_id = ?;
                    """,
                    [(ckey, now, job_id, uid) for uid, ckey in unit_keys.items()],
                )
            conn.execute(
                "UPDATE jobs SET completed_units = 0, updated_at = ? WHERE job_id = ?;",
                (now, job_id),
            )
            conn.execute("DELETE FROM unit_repairs WHERE job_id = ?;", (job_id,))
            return int(cur.rowcount)

        return int(self._run_write_tx(_reset))

    def delete_job(self, job_id: str) -> None:
        """Delete a job, its progress rows, and any materialized editor index rows."""

        def _delete(conn: sqlite3.Connection) -> None:
            if self._editor_index_table_exists_locked():
                conn.execute("DELETE FROM editor_unit_index WHERE job_id = ?;", (job_id,))
            conn.execute("DELETE FROM jobs WHERE job_id = ?;", (job_id,))

        self._run_write_tx(_delete)

    def get_latest_job_for_project(
        self,
        project_root: str | Path,
        *,
        prefer_completed: bool = False,
    ) -> JobRecord | None:
        """Fetch the most recently updated translation job for a project root."""
        resolved = str(Path(project_root).resolve())
        order_clause = (
            "CASE WHEN status = 'completed' THEN 0 ELSE 1 END, updated_at DESC, rowid DESC"
            if prefer_completed
            else "updated_at DESC, rowid DESC"
        )
        with self._lock:
            self._ensure_open_locked()
            row = self._conn.execute(
                f"""
                SELECT * FROM jobs
                WHERE project_root = ? OR project_root = ?
                ORDER BY {order_clause}
                LIMIT 1;
                """,
                (resolved, str(project_root)),
            ).fetchone()
            # Windows paths are case-insensitive; use casefold() since SQLite LOWER() is ASCII-only.
            if row is None and os.name == "nt":
                resolved_cf = os.path.normcase(resolved).casefold()
                raw_cf = os.path.normcase(str(project_root)).casefold()
                for candidate in self._conn.execute(f"SELECT * FROM jobs ORDER BY {order_clause};"):
                    cand_cf = os.path.normcase(str(candidate["project_root"])).casefold()
                    if cand_cf == resolved_cf or cand_cf == raw_cf:
                        row = candidate
                        break
            return _row_to_job_record(row) if row is not None else None

    def get_unit_progress_map(self, job_id: str) -> dict[str, UnitProgressRecord]:
        """Return `{unit_id: UnitProgressRecord}` for a job."""
        return {rec.unit_id: rec for rec in self.list_job_progress(job_id)}

    def get_human_edits_by_source_and_bucket(
        self,
        source_lang: str | None = None,
    ) -> dict[tuple[str, str], CacheEntry]:
        """Return latest human_edit CacheEntry per `(source_hash, context_bucket)`."""
        with self._lock:
            self._ensure_open_locked()
            if source_lang is None:
                rows = self._conn.execute(
                    """
                    SELECT * FROM translations
                    WHERE origin = 'human_edit'
                    ORDER BY updated_at ASC, rowid ASC;
                    """
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM translations
                    WHERE origin = 'human_edit' AND source_lang = ?
                    ORDER BY updated_at ASC, rowid ASC;
                    """,
                    (source_lang,),
                ).fetchall()
        out: dict[tuple[str, str], CacheEntry] = {}
        for row in rows:
            entry = _row_to_cache_entry(row)
            out[(entry.source_hash, entry.context_bucket)] = entry
        return out

    def get_non_human_texts_by_source_and_bucket(
        self,
        source_lang: str | None = None,
    ) -> dict[tuple[str, str], set[str]]:
        """Return existing non-human translated strings indexed by `(source_hash, bucket)`."""
        with self._lock:
            self._ensure_open_locked()
            if source_lang is None:
                rows = self._conn.execute(
                    """
                    SELECT source_hash, context_bucket, translated_text
                    FROM translations
                    WHERE origin != 'human_edit';
                    """
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT source_hash, context_bucket, translated_text
                    FROM translations
                    WHERE origin != 'human_edit' AND source_lang = ?;
                    """,
                    (source_lang,),
                ).fetchall()
        out: dict[tuple[str, str], set[str]] = {}
        for row in rows:
            out.setdefault((row["source_hash"], row["context_bucket"]), set()).add(
                row["translated_text"]
            )
        return out

    def upsert_unit_repairs(self, records: Sequence[UnitRepairRecord]) -> int:
        """Persist or update a batch of QA repair records atomically."""
        if not records:
            return 0
        now = _utc_now_iso()
        params = [
            (
                rec.job_id,
                rec.unit_id,
                rec.source_lang or "en",
                rec.source_hash,
                rec.status,
                rec.origin_tier,
                rec.original_text,
                rec.repaired_text,
                json.dumps(list(rec.qa_flags_before), ensure_ascii=False),
                json.dumps(list(rec.qa_flags_after), ensure_ascii=False),
                rec.provider,
                rec.model,
                rec.prompt_version,
                rec.attempts,
                rec.last_error,
                rec.created_at or now,
                rec.updated_at or now,
            )
            for rec in records
        ]

        def _write(conn: sqlite3.Connection) -> int:
            conn.executemany(_UPSERT_UNIT_REPAIR_SQL, params)
            return len(params)

        return int(self._run_write_tx(_write))

    def get_unit_repair(
        self,
        job_id: str,
        unit_id: str,
        source_lang: str,
        source_hash: str,
    ) -> UnitRepairRecord | None:
        """Fetch a single QA repair record by composite primary key."""
        with self._lock:
            self._ensure_open_locked()
            row = self._conn.execute(
                """
                SELECT * FROM unit_repairs
                WHERE job_id = ? AND unit_id = ? AND source_lang = ? AND source_hash = ?;
                """,
                (job_id, unit_id, source_lang or "en", source_hash),
            ).fetchone()
            return _row_to_unit_repair_record(row) if row is not None else None

    def get_unit_repairs_batch(
        self,
        job_id: str,
        source_lang: str,
        keys: Sequence[tuple[str, str]],
    ) -> dict[tuple[str, str], UnitRepairRecord]:
        """Fetch QA repair records for `(unit_id, source_hash)` pairs in bounded chunks."""
        unique_keys = list(dict.fromkeys(keys))
        if not unique_keys:
            return {}
        eff_lang = source_lang or "en"
        out: dict[tuple[str, str], UnitRepairRecord] = {}
        with self._lock:
            self._ensure_open_locked()
            for start in range(0, len(unique_keys), _REPAIR_BATCH_CHUNK_SIZE):
                chunk = unique_keys[start : start + _REPAIR_BATCH_CHUNK_SIZE]
                values_clause = ", ".join("(?, ?)" for _ in chunk)
                flat_params: list[Any] = [job_id, eff_lang]
                for uid, shash in chunk:
                    flat_params.append(uid)
                    flat_params.append(shash)
                rows = self._conn.execute(
                    f"""
                    SELECT * FROM unit_repairs
                    WHERE job_id = ? AND source_lang = ?
                      AND (unit_id, source_hash) IN (VALUES {values_clause});
                    """,
                    flat_params,
                ).fetchall()
                for row in rows:
                    rec = _row_to_unit_repair_record(row)
                    out[(rec.unit_id, rec.source_hash)] = rec
        return out

    def list_unit_repairs(
        self,
        job_id: str,
        *,
        source_lang: str | None = None,
        status: UnitRepairStatus | None = None,
    ) -> list[UnitRepairRecord]:
        """List QA repair records for a job with optional source_lang and status filters."""
        clauses = ["job_id = ?"]
        params: list[Any] = [job_id]
        if source_lang is not None:
            clauses.append("source_lang = ?")
            params.append(source_lang)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        where_sql = " AND ".join(clauses)
        with self._lock:
            self._ensure_open_locked()
            rows = self._conn.execute(
                f"SELECT * FROM unit_repairs WHERE {where_sql} ORDER BY rowid ASC;",
                params,
            ).fetchall()
        return [_row_to_unit_repair_record(row) for row in rows]

    def delete_unit_repairs(
        self,
        job_id: str,
        *,
        source_lang: str | None = None,
    ) -> int:
        """Delete QA repair records for a job (optionally scoped to one source_lang)."""

        def _delete(conn: sqlite3.Connection) -> int:
            if source_lang is None:
                cur = conn.execute("DELETE FROM unit_repairs WHERE job_id = ?;", (job_id,))
            else:
                cur = conn.execute(
                    "DELETE FROM unit_repairs WHERE job_id = ? AND source_lang = ?;",
                    (job_id, source_lang),
                )
            return int(cur.rowcount)

        return int(self._run_write_tx(_delete))
