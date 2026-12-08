"""Hardened local FastAPI backend, async job manager, and localhost security primitives."""

from rpgmv_id.web.job_manager import (
    JobConflictError,
    JobManager,
    JobNotFoundError,
    ScanNotFoundError,
)
from rpgmv_id.web.security import (
    DEFAULT_WEB_HOST,
    DEFAULT_WEB_PORT,
    CredentialStore,
    SecretRedactingFilter,
    UnsafeArchiveError,
    find_available_port,
    safe_extract_zip,
)
from rpgmv_id.web.server import create_app

__all__ = [
    "DEFAULT_WEB_HOST",
    "DEFAULT_WEB_PORT",
    "CredentialStore",
    "JobConflictError",
    "JobManager",
    "JobNotFoundError",
    "ScanNotFoundError",
    "SecretRedactingFilter",
    "UnsafeArchiveError",
    "create_app",
    "find_available_port",
    "safe_extract_zip",
]
