"""AI provider HTTP client, secret redaction, model guards, and cost estimator."""

from __future__ import annotations

import asyncio
import email.utils
import importlib.util
import ipaddress
import json
import math
import random
import re
import socket
import threading
import time
import urllib.parse
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Literal, Self

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationInfo, field_validator

from lokarpg.core.models import (
    MAX_FALLBACK_CHAIN,
    AIProviderKind,
    BillingTier,
    CostEstimate,
    GameStyleProfile,
    OllamaStatusResponse,
    TranslationItem,
    TranslationMode,
)
from lokarpg.core.shield import normalize_for_translation
from lokarpg.translators._http import (
    PinnedDNSTransport,
    is_blocked_ip,
    read_capped_response,
)
from lokarpg.translators.base import (
    AsyncRateLimiter,
    BackendTelemetry,
    CircuitBreaker,
    DailyQuotaExhaustedError,
    PaymentRequiredError,
    TokenBucketPacer,
    TranslationBackendError,
)

if TYPE_CHECKING:
    from lokarpg.translators.free_google import ShortPhraseDict

AIStage = Literal["profiler", "translator", "repair"]
AIOutputFormat = Literal["auto", "json_schema", "jsonl", "plain_text"]

PRICING_TABLE_DATE = "2026-12"
GEMINI_2027_RATE_HIKE_DATE = date(2027, 1, 1)
GEMINI_2027_CACHE_WRITE_SURCHARGE_DATE = date(2027, 1, 12)
DEEPSEEK_FLASH_OFFPEAK_PRICING: dict[str, float] = {
    "cache_hit": 0.003,
    "cache_miss": 0.15,
    "output": 0.60,
}


def is_deepseek_peak(dt: datetime | None = None) -> bool:
    """Return True during DeepSeek Peak hours (Mon-Fri 01:00-04:00 & 06:00-10:00 UTC)."""
    raw_dt = dt if dt is not None else datetime.now(UTC)
    now_utc = raw_dt.replace(tzinfo=UTC) if raw_dt.tzinfo is None else raw_dt.astimezone(UTC)
    if now_utc.weekday() >= 5:
        return False
    mins = now_utc.hour * 60 + now_utc.minute
    return (60 <= mins < 240) or (360 <= mins < 600)


def get_deepseek_offpeak_status(dt: datetime | None = None) -> dict[str, Any]:
    """Return DeepSeek Peak/Off-Peak schedule status and deepseek-flash pricing per 1M tokens."""
    raw_dt = dt if dt is not None else datetime.now(UTC)
    now_utc = raw_dt.replace(tzinfo=UTC) if raw_dt.tzinfo is None else raw_dt.astimezone(UTC)
    now_wib = now_utc + timedelta(hours=7)
    peak = is_deepseek_peak(now_utc)
    return {
        "is_peak": peak,
        "is_off_peak": not peak,
        "period": "peak" if peak else "off_peak",
        "label": "Peak" if peak else "Off-Peak",
        "checked_at_utc": now_utc.isoformat(),
        "checked_at_wib": now_wib.strftime("%Y-%m-%d %H:%M WIB"),
        "peak_hours_utc": "Mon-Fri 01:00-04:00 & 06:00-10:00 UTC",
        "peak_hours_wib": "Sen-Jum 08:00-11:00 & 13:00-17:00 WIB",
        "deepseek_flash_pricing_per_1m": dict(DEEPSEEK_FLASH_OFFPEAK_PRICING),
    }


_RATE_LIMIT_STATUSES = frozenset({429})
_TRANSIENT_SERVER_STATUSES = frozenset({408, 500, 502, 503, 504, 520, 521, 522, 523, 524, 529})
DEFAULT_RATE_LIMITS_BY_PROVIDER: dict[AIProviderKind, tuple[int | None, int | None]] = {
    "gemini": (12, 200_000),
    "groq": (25, 8_000),
    "openrouter": (18, None),
    "deepseek": (120, None),
    "mistral": (120, None),
    "openai_compat": (120, None),
    "ollama": (None, None),
}
_GEMINI_BLOCK_FINISH_REASONS = frozenset(
    {"SAFETY", "PROHIBITED_CONTENT", "RECITATION", "BLOCKLIST", "SPII"}
)

_DEFAULT_BASE_URLS: dict[AIProviderKind, str] = {
    "openai_compat": "https://api.openai.com/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "groq": "https://api.groq.com/openai/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
    "mistral": "https://api.mistral.ai/v1",
    "ollama": "http://localhost:11434",
}

ENV_KEY_BY_PROVIDER: dict[str, tuple[str, ...]] = {
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "deepseek": ("DEEPSEEK_API_KEY",),
    "groq": ("GROQ_API_KEY",),
    "openrouter": ("OPENROUTER_API_KEY",),
    "openai_compat": ("OPENAI_API_KEY",),
    "mistral": ("MISTRAL_API_KEY",),
    "ollama": (),
}

DEFAULT_MODEL_BY_PROVIDER: dict[AIProviderKind, str] = {
    "gemini": "gemini-3.5-flash-lite",
    "deepseek": "deepseek-flash",
    "groq": "openai/gpt-oss-20b",
    "openrouter": "openrouter/free",
    "openai_compat": "gpt-6-luna",
    "mistral": "mistral-small-latest",
    "ollama": "qwen3:8b",
}

PROVIDER_MODEL_PRESETS: dict[AIProviderKind, tuple[dict[str, Any], ...]] = {
    "gemini": (
        {
            "id": "gemini-3.5-flash-lite",
            "label": "gemini-3.5-flash-lite (Default)",
            "note": "Free 15 RPM / 250K TPM / 500 RPD; Paid $0.30/$2.50",
            "paid_only": False,
        },
        {
            "id": "gemini-3.1-flash-lite",
            "label": "gemini-3.1-flash-lite",
            "note": "Free 15 RPM / 250K TPM / 500 RPD",
            "paid_only": False,
        },
        {
            "id": "gemini-3.6-flash",
            "label": "gemini-3.6-flash",
            "note": "Free 5 RPM / 20 RPD; Paid $0.75/$3.75",
            "paid_only": False,
        },
        {
            "id": "gemini-3.8-flash",
            "label": "gemini-3.8-flash",
            "note": "Free 5 RPM / 20 RPD; Paid $0.75/$3.75",
            "paid_only": False,
        },
        {
            "id": "gemma-4-31b-it",
            "label": "gemma-4-31b-it",
            "note": "Free-only 30 RPM / 16K TPM / 14.4K RPD",
            "paid_only": False,
        },
        {
            "id": "gemma-4-26b-a4b-it",
            "label": "gemma-4-26b-a4b-it",
            "note": "Free-only 30 RPM / 16K TPM / 14.4K RPD",
            "paid_only": False,
        },
    ),
    "deepseek": (
        {
            "id": "deepseek-flash",
            "label": "deepseek-flash (Non-thinking)",
            "note": "Cepat dan ekonomis untuk dialog RPG panjang",
            "paid_only": False,
        },
        {
            "id": "deepseek-v4-pro",
            "label": "deepseek-v4-pro",
            "note": "Kualitas naratif EN/JP->ID tinggi",
            "paid_only": False,
        },
        {
            "id": "deepseek-chat",
            "label": "deepseek-chat",
            "note": "Model publik resmi DeepSeek V3 (non-thinking)",
            "paid_only": False,
        },
        {
            "id": "deepseek-reasoner",
            "label": "deepseek-reasoner",
            "note": "Model publik resmi DeepSeek reasoning",
            "paid_only": False,
        },
    ),
    "groq": (
        {
            "id": "openai/gpt-oss-120b",
            "label": "openai/gpt-oss-120b",
            "note": "Free 30 RPM / 8K TPM / 1K RPD",
            "paid_only": False,
        },
        {
            "id": "openai/gpt-oss-20b",
            "label": "openai/gpt-oss-20b",
            "note": "Free 30 RPM / 8K TPM / 1K RPD",
            "paid_only": False,
        },
        {
            "id": "qwen/qwen3.8-27b",
            "label": "qwen/qwen3.8-27b",
            "note": "Free 30 RPM / 8K TPM / 1K RPD",
            "paid_only": False,
        },
    ),
    "openrouter": (
        {
            "id": "openrouter/free",
            "label": "openrouter/free",
            "note": "Router gratis otomatis",
            "paid_only": False,
        },
        {
            "id": "google/gemma-4-26b-a4b-it:free",
            "label": "google/gemma-4-26b-a4b-it:free",
            "note": "Gemma 4 26B tier gratis",
            "paid_only": False,
        },
        {
            "id": "google/gemma-4-31b-it:free",
            "label": "google/gemma-4-31b-it:free",
            "note": "Gemma 4 31B tier gratis",
            "paid_only": False,
        },
        {
            "id": "tencent/hy4-flash:free",
            "label": "tencent/hy4-flash:free",
            "note": "Hunyuan Flash tier gratis",
            "paid_only": False,
        },
        {
            "id": "deepseek/deepseek-v4-flash-0731",
            "label": "deepseek/deepseek-v4-flash-0731",
            "note": "DeepSeek v4 Flash",
            "paid_only": False,
        },
        {
            "id": "qwen/qwen3-32b",
            "label": "qwen/qwen3-32b",
            "note": "Qwen 3 32B open-weight",
            "paid_only": False,
        },
        {
            "id": "qwen/qwen3-235b-a22b:free",
            "label": "qwen/qwen3-235b-a22b:free",
            "note": "Qwen 3 235B MoE tier gratis",
            "paid_only": False,
        },
        {
            "id": "mistralai/mistral-small-3.2-24b-instruct",
            "label": "mistralai/mistral-small-3.2-24b-instruct",
            "note": "Mistral Small 3.2 24B open-weight",
            "paid_only": False,
        },
    ),
    "openai_compat": (
        {
            "id": "gpt-6-luna",
            "label": "gpt-6-luna",
            "note": "OpenAI cepat (reasoning.effort=none)",
            "paid_only": False,
        },
        {
            "id": "gpt-6.1-terra",
            "label": "gpt-6.1-terra",
            "note": "OpenAI / kompatibel kualitas tinggi",
            "paid_only": False,
        },
    ),
    "mistral": (
        {
            "id": "mistral-small-latest",
            "label": "mistral-small-latest",
            "note": "Memerlukan tier berbayar Mistral (HTTP 402 pada tier gratis)",
            "paid_only": True,
        },
        {
            "id": "ministral-3-14b",
            "label": "ministral-3-14b",
            "note": "Memerlukan tier berbayar Mistral",
            "paid_only": True,
        },
        {
            "id": "ministral-3-8b",
            "label": "ministral-3-8b",
            "note": "Memerlukan tier berbayar Mistral",
            "paid_only": True,
        },
    ),
    "ollama": (
        {
            "id": "qwen3:8b",
            "label": "qwen3:8b",
            "note": "Lokal 8B default (VRAM ~5 GB, RAM >=8 GB, Apache-2.0)",
            "paid_only": False,
        },
        {
            "id": "sailor2:8b",
            "label": "sailor2:8b",
            "note": "Model Asia Tenggara 8B (VRAM ~5 GB, RAM >=8 GB, Apache-2.0)",
            "paid_only": False,
        },
        {
            "id": "translategemma:4b",
            "label": "translategemma:4b",
            "note": "Khusus Stage 2 ringan 4B (VRAM ~3 GB, bukan Stage 1)",
            "paid_only": False,
        },
        {
            "id": "gemma4:e4b",
            "label": "gemma4:e4b",
            "note": "Lokal ringan 4B (VRAM ~5 GB, RAM >=8 GB)",
            "paid_only": False,
        },
        {
            "id": "gemma4:12b",
            "label": "gemma4:12b",
            "note": "Opsional 12B (VRAM >=10-12 GB, bisa spill di 8 GB)",
            "paid_only": False,
        },
        {
            "id": "qwen3:14b",
            "label": "qwen3:14b",
            "note": "Opsional 14B (VRAM >=12 GB, RAM >=16 GB)",
            "paid_only": False,
        },
        {
            "id": "gemma4:26b",
            "label": "gemma4:26b",
            "note": "Lokal MoE 26B (~17 GB, RAM >=24 GB)",
            "paid_only": False,
        },
        {
            "id": "gemma4:31b",
            "label": "gemma4:31b",
            "note": "Lokal 31B (~20 GB, RAM >=24 GB)",
            "paid_only": False,
        },
        {
            "id": "translategemma:12b",
            "label": "translategemma:12b",
            "note": "Khusus Stage 2 opsional 12B (~8 GB, bukan Stage 1)",
            "paid_only": False,
        },
    ),
}

PROVIDER_METADATA: dict[AIProviderKind, dict[str, Any]] = {
    "gemini": {
        "label": "Google Gemini",
        "hint": "Rekomendasi EN/JP->ID cepat; Free 15 RPM / 250K TPM / 500 RPD.",
        "notice": "",
        "paid_only": False,
        "supports_billing_tier": True,
        "supports_base_url": False,
        "requires_api_key": True,
    },
    "deepseek": {
        "label": "DeepSeek",
        "hint": "Kualitas naratif EN/JP->ID tinggi untuk dialog RPG panjang.",
        "notice": "",
        "paid_only": False,
        "supports_base_url": False,
        "requires_api_key": True,
    },
    "groq": {
        "label": "Groq Cloud",
        "hint": "Inferensi sangat cepat (batas Free 30 RPM / 8K TPM / 1K RPD).",
        "notice": "Batas Free Groq Cloud: 30 RPM / 8K TPM / 1K RPD.",
        "paid_only": False,
        "supports_base_url": False,
        "requires_api_key": True,
    },
    "openrouter": {
        "label": "OpenRouter",
        "hint": "Akses fleksibel ke model gratis (:free) maupun berbayar.",
        "notice": "",
        "paid_only": False,
        "supports_base_url": False,
        "requires_api_key": True,
    },
    "openai_compat": {
        "label": "OpenAI / OpenAI-Compatible",
        "hint": "OpenAI (gpt-6-luna / gpt-6.1-terra) atau endpoint /v1/chat/completions.",
        "notice": "",
        "paid_only": False,
        "supports_base_url": True,
        "requires_api_key": False,
        "base_url_presets": (
            {"label": "OpenAI", "url": "https://api.openai.com/v1"},
            {"label": "OpenRouter", "url": "https://openrouter.ai/api/v1"},
            {"label": "NanoGPT", "url": "https://nano-gpt.com/api/v1"},
            {"label": "LM Studio", "url": "http://localhost:1234/v1"},
            {"label": "llama-server", "url": "http://localhost:8080/v1"},
            {"label": "KoboldCpp", "url": "http://localhost:5001/v1"},
        ),
    },
    "mistral": {
        "label": "Mistral (Berbayar)",
        "hint": "Model Mistral terbaru (memerlukan tier berbayar aktif).",
        "notice": "Info: Mistral memerlukan tier berbayar (HTTP 402 pada akun gratis).",
        "paid_only": True,
        "supports_base_url": False,
        "requires_api_key": True,
    },
    "ollama": {
        "label": "Ollama (Lokal Offline)",
        "hint": "100% offline di komputer sendiri tanpa API key.",
        "notice": "",
        "paid_only": False,
        "supports_base_url": True,
        "requires_api_key": False,
    },
}


def get_provider_catalog_payload() -> dict[str, Any]:
    """Return provider metadata and verified model presets (plus DeepSeek Off-Peak) for Web UI."""
    off_peak = get_deepseek_offpeak_status()
    providers: dict[str, Any] = {}
    for prov_id, meta in PROVIDER_METADATA.items():
        entry: dict[str, Any] = {
            **meta,
            "default_model": DEFAULT_MODEL_BY_PROVIDER[prov_id],
            "models": list(PROVIDER_MODEL_PRESETS[prov_id]),
        }
        if prov_id == "deepseek":
            entry["off_peak"] = off_peak
        if "base_url_presets" in entry:
            entry["base_url_presets"] = [dict(p) for p in entry["base_url_presets"]]
        providers[prov_id] = entry
    return {
        "default_provider": "gemini",
        "max_fallback_chain": MAX_FALLBACK_CHAIN,
        "deepseek_off_peak": off_peak,
        "providers": providers,
    }


_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.IGNORECASE | re.DOTALL)
_CODE_FENCE_RE = re.compile(r"^```(?:jsonl?|text)?\s*|\s*```$", re.IGNORECASE)
_BEARER_REDACTED_TAIL_RE = re.compile(
    r"(Bearer\s+\[REDACTED\])(?:(?!%26)[^\s,;}\]\"'&)])+",
    re.IGNORECASE,
)
_SECRET_TOKEN_RE = re.compile(
    r"(?:Bearer\s+(?!\[REDACTED\](?:[\s,;}\]\"'&)]|%26|$))"
    r"(?:\[REDACTED\]|(?!%26)[^\s,;}\]\"'&)]){6,}"
    r"|(?<![A-Za-z0-9])sk-(?:ant-|or-v1-|proj-|svcacct-|admin-)?[A-Za-z0-9._-]{8,}"
    r"|(?<![A-Za-z0-9])csk-[A-Za-z0-9._-]{8,}"
    r"|(?<![A-Za-z0-9])pplx-[A-Za-z0-9._-]{8,}"
    r"|(?<![A-Za-z0-9])xai-[A-Za-z0-9._-]{8,}"
    r"|(?<![A-Za-z0-9])nvapi-[A-Za-z0-9._-]{6,}"
    r"|(?<![A-Za-z0-9])tvly-[A-Za-z0-9._-]{6,}"
    r"|(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{8,}"
    r"|(?<![A-Za-z0-9])(?:gsk|hf|ghp|gho|fw|r8)_[A-Za-z0-9._-]{8,}"
    r"|(?<![A-Za-z0-9])tgp_v1_[A-Za-z0-9._-]{8,}"
    r"|(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{8,})",
    re.IGNORECASE,
)
_URL_USERINFO_RE = re.compile(
    r"((?:https?|socks(?:4|4a|5|5h)?)://)"
    r"(?:([^/\s:@\"']+:)(?!\[REDACTED\]@)([^/\s\"']+)|(?!\[REDACTED\]@)([^/\s:@\"']+))@",
    re.IGNORECASE,
)
_QUERY_TOKEN_RE = re.compile(
    r"((?:[?&#]|%3[Ff]|%26|%23)"
    r"(?:x[-_]?api[-_]?key|api[-_]?key|api[-_]?token|access[-_]?token|auth[-_]?token"
    r"|client[-_]?secret|secret|password|passwd|auth|token|key)"
    r"(?:=|%3[Dd]))"
    r"((?:(?!%26|%23)[^&#\s\"')])+)",
    re.IGNORECASE,
)


_MODERATION_403_TOKENS: tuple[str, ...] = (
    "flagged",
    "moderation",
    "content policy",
    "content_policy",
    "safety",
    "prohibited",
    "nsfw",
    "inappropriate",
    "harmful",
)
_CONTEXT_OVERFLOW_TOKENS: tuple[str, ...] = (
    "context_length_exceeded",
    "maximum context length",
    "context window",
    "too many tokens",
    "prompt is too long",
    "exceeds the context",
    "exceeds maximum context",
)
_MODEL_NOT_FOUND_TOKENS: tuple[str, ...] = (
    "model_not_found",
    "model_decommissioned",
    "does not exist",
    "no such model",
    "unknown model",
    "not a valid model",
    "model is deprecated",
)


def _extract_error_text(err: dict[str, Any] | None, body_text: str) -> str:
    parts = [body_text]
    if isinstance(err, dict):
        for field in ("code", "type", "status", "message", "detail"):
            val = err.get(field)
            if val:
                parts.append(str(val))
        meta = err.get("metadata")
        if isinstance(meta, dict):
            raw_meta = meta.get("raw")
            if raw_meta:
                parts.append(str(raw_meta))
    return " ".join(parts).lower()


def _is_moderation_403(
    status_code: int,
    body_text: str,
    err: dict[str, Any] | None = None,
) -> bool:
    if status_code != 403:
        return False
    joined = _extract_error_text(err, body_text)
    return any(tok in joined for tok in _MODERATION_403_TOKENS)


def _is_context_length_error(
    status_code: int,
    body_text: str,
    err: dict[str, Any] | None = None,
) -> bool:
    if status_code == 413:
        return True
    if status_code not in (400, 422):
        return False
    joined = _extract_error_text(err, body_text)
    return any(tok in joined for tok in _CONTEXT_OVERFLOW_TOKENS)


def _is_fatal_model_not_found_error(
    status_code: int,
    body_text: str,
    err: dict[str, Any] | None,
    *,
    has_json_schema: bool,
) -> bool:
    if status_code not in (400, 404):
        return False
    joined = _extract_error_text(err, body_text)
    if any(tok in joined for tok in _MODEL_NOT_FOUND_TOKENS):
        return True
    return status_code == 404 and not has_json_schema


def _is_auth_key_error(
    status_code: int,
    body_text: str,
    err: dict[str, Any] | None = None,
) -> bool:
    if status_code == 401:
        return True
    if status_code == 403:
        return not _is_moderation_403(status_code, body_text, err)
    if status_code == 400:
        upper_body = body_text.upper()
        return any(
            tok in upper_body for tok in ("API_KEY_INVALID", "PERMISSION_DENIED", "INVALID_API_KEY")
        )
    return False


_HEADER_KV_RE = re.compile(
    r"((?<![?&])(?:['\"])?(?:x-goog-api-key|x-api-key|x-auth-token|x-local-token"
    r"|proxy-authorization|authorization|set-cookie|cookie|api-key|api_key|apikey"
    r"|access_token)"
    r"(?:['\"])?\s*[=:]\s*(?:['\"])?(?:(?:Bearer|Basic|Token|ApiKey|Key|Digest)\s+)?)"
    r"(?!\[REDACTED\](?:[\s,;}\]\"'&)]|%26|$)"
    r"|(?:Basic|Token|Bearer|ApiKey|Key|Digest)\s+\[REDACTED\](?:[\s,;}\]\"'&)]|%26|$))"
    r"(?:(?!%26)[^'\"\s,;}\&])+",
    re.IGNORECASE,
)
_TEXT_REFUSAL_RE = re.compile(
    r"^\s*(?:As\s+an\s+AI\b"
    r"|(?:I(?:'m|\s+am)?\s+sorry,?\s+(?:but\s+)?)?"
    r"I\s+(?:cannot|can't|am\s+unable\s+to)\s+"
    r"(?:translate|assist|process|fulfill|complete|continue)\b"
    r"|(?:I(?:'m|\s+am)?\s+sorry,?\s+(?:but\s+)?)?"
    r"I\s+(?:cannot|can't)\s+help\s+(?:with|you\s+with)\s+(?:this|that)\b"
    r"|(?:This|That)\s+(?:request\s+)?(?:violates|goes\s+against)\s+"
    r"(?:my|our)\s+(?:safety\s+)?(?:guidelines|policies|policy)\b"
    r"|Maaf,?\s*saya\s+tidak\s+(?:bisa|dapat)\s+"
    r"(?:menerjemahkan|membantu|memproses|melanjutkan|memenuhi)\b)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class _ModelPricing:
    in_min_per_1m: float
    out_min_per_1m: float
    in_max_per_1m: float
    out_max_per_1m: float
    cache_hit_factor: float = 1.0
    min_cache_tokens: int = 0
    cache_write_factor: float = 1.0


_PROVIDER_DEFAULT_PRICING: dict[AIProviderKind, _ModelPricing] = {
    "gemini": _ModelPricing(0.30, 2.50, 0.30, 2.50, cache_hit_factor=0.25),
    "deepseek": _ModelPricing(0.15, 0.60, 0.30, 1.20, cache_hit_factor=0.25),
    "groq": _ModelPricing(0.17, 0.36, 0.17, 0.36, cache_hit_factor=1.0),
    "openrouter": _ModelPricing(0.15, 0.60, 0.30, 1.20, cache_hit_factor=0.5),
    "openai_compat": _ModelPricing(0.25, 1.00, 0.25, 1.00, cache_hit_factor=0.5),
    "mistral": _ModelPricing(0.20, 0.60, 0.20, 0.60, cache_hit_factor=1.0),
    "ollama": _ModelPricing(0.0, 0.0, 0.0, 0.0, cache_hit_factor=1.0),
}


class UnsupportedModelStageError(ValueError):
    """Raised when a model cannot legally run in the requested pipeline stage."""


class AIRefusalError(RuntimeError):
    """Raised when a provider blocks, filters, or refuses a translation prompt."""

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}" if detail else reason)


_OPENROUTER_JSONL_AUTO_HINTS: tuple[str, ...] = (
    ":free",
    "openrouter/free",
    "qwen",
    "mistral",
    "deepseek",
    "gemma",
    "llama",
    "hy4",
)
_OPENAI_REASONING_MODEL_RE = re.compile(r"^(?:o[134](?:$|[-._:])|gpt-5(?:$|[-._:]))")
_OPENAI_GPT6_LUNA_RE = re.compile(r"^gpt-6-luna(?:$|[-._:])")
_OPENAI_REASONING_PREFIX_RE = re.compile(r"^(?:o[134]|gpt-5)(?:$|[-._:])")
_REASONING_MODEL_HINTS_RE = re.compile(
    r"(?:deepseek-reasoner|deepseek-r1|(?:^|[/:_-])r1(?:$|[-._:])|gpt-oss|qwq|magistral)"
)
_EXTRA_PARAMS_USER_OVERRIDABLE_KEYS: frozenset[str] = frozenset(
    {"max_tokens", "max_completion_tokens", "temperature"}
)


def openrouter_prefers_prompt_json(model_id: str) -> bool:
    """Return True when an OpenRouter model should avoid strict json_schema under auto mode."""
    lower = model_id.strip().lower()
    return any(hint in lower for hint in _OPENROUTER_JSONL_AUTO_HINTS)


def is_openai_reasoning_model(model_id: str) -> bool:
    """Return True for OpenAI o-series/GPT-5 models needing max_completion_tokens."""
    lower = model_id.strip().lower()
    if not lower:
        return False
    bare = lower.rsplit("/", 1)[-1]
    if _OPENAI_REASONING_MODEL_RE.match(bare) is not None:
        return True
    parts = lower.split("/")
    return len(parts) >= 2 and _OPENAI_REASONING_PREFIX_RE.match(parts[-2]) is not None


def _parse_official_openai_base_url(base_url: str | None) -> str:
    """Validate and normalize an official HTTPS api.openai.com base URL, or raise ValueError."""
    raw = (base_url or "").strip() or "https://api.openai.com/v1"
    try:
        parsed = urllib.parse.urlsplit(raw)
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"Invalid OpenAI batch base URL: {base_url!r}") from exc
    host = (parsed.hostname or "").strip().lower()
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise ValueError(f"Invalid OpenAI batch base URL (https required): {base_url!r}")
    if host != "api.openai.com" or port not in (None, 443):
        raise ValueError(
            f"Unsupported OpenAI batch base URL host/port (must be https://api.openai.com): "
            f"{base_url!r}"
        )
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"OpenAI batch base URL must not include userinfo: {base_url!r}")
    if parsed.query or parsed.fragment:
        raise ValueError(f"OpenAI batch base URL must not include query or fragment: {base_url!r}")
    path = parsed.path.rstrip("/")
    if not path:
        path = "/v1"
    elif path != "/v1":
        raise ValueError(f"Unsupported OpenAI batch base URL path: {base_url!r}")
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def _is_official_openai_base_url(base_url: str | None) -> bool:
    """Return True only for official HTTPS api.openai.com endpoints (strict host/path/no dot)."""
    try:
        _parse_official_openai_base_url(base_url)
    except ValueError:
        return False
    return True


def is_gpt6_luna_model(model_id: str) -> bool:
    """Return True when `model_id` refers to the gpt-6-luna family (exact stem match)."""
    bare = model_id.strip().lower().rsplit("/", 1)[-1]
    return _OPENAI_GPT6_LUNA_RE.match(bare) is not None


def is_reasoning_model(provider: AIProviderKind, model_id: str) -> bool:
    """Return True for models with residual chain-of-thought needing wider token headroom."""
    lower = model_id.strip().lower()
    if provider == "deepseek" and "deepseek-flash" in lower:
        return False
    if is_openai_reasoning_model(lower):
        return True
    return _REASONING_MODEL_HINTS_RE.search(lower) is not None


def is_local_base_url(base_url: str | None) -> bool:
    """Return True when base_url targets localhost, .local, or a non-metadata private LAN IP."""
    if not base_url or not base_url.strip():
        return False
    try:
        parsed = urllib.parse.urlsplit(base_url.strip())
    except ValueError:
        return False
    host = (parsed.hostname or "").strip().rstrip(".").lower()
    if not host:
        return False
    if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
        return True
    ip = _parse_ip_literal(host)
    if ip is None:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if (
        ip in _CLOUD_METADATA_IPS
        or ip in _AWS_IPV6_IMDS_NET
        or ip.is_unspecified
        or ip.is_link_local
        or ip.is_multicast
    ):
        return False
    return ip.is_loopback or ip.is_private


def is_local_openai_compat(provider: AIProviderKind, base_url: str | None) -> bool:
    """Return True when openai_compat targets a local or private-LAN inference server."""
    return provider == "openai_compat" and is_local_base_url(base_url)


def is_paid_tier_config(
    provider: AIProviderKind,
    model_id: str,
    *,
    billing_tier: BillingTier = "free",
    base_url: str | None = None,
) -> bool:
    """Return True when the provider/model targets a paid cloud tier with higher throughput."""
    if provider in ("deepseek", "mistral"):
        return True
    if provider == "openai_compat":
        return not is_local_base_url(base_url)
    if provider == "gemini":
        return billing_tier == "paid"
    if provider == "openrouter":
        lower = model_id.strip().lower()
        return bool(lower) and ":free" not in lower and lower != "openrouter/free"
    return False


_CLOUD_METADATA_HOSTS: frozenset[str] = frozenset(
    {"metadata.google.internal", "metadata.goog", "metadata"}
)
_CLOUD_METADATA_IPS: frozenset[ipaddress.IPv4Address | ipaddress.IPv6Address] = frozenset(
    {
        ipaddress.ip_address("100.100.100.200"),
        ipaddress.ip_address("169.254.169.254"),
    }
)
_AWS_IPV6_IMDS_NET = ipaddress.IPv6Network("fd00:ec2::/64")
_WILDCARD_DNS_SUFFIXES = (".nip.io", ".sslip.io", ".xip.io", ".traefik.me")
_HEX_IPV4_LABEL_RE = re.compile(r"^[0-9a-f]{8}$")
_DASH_IPV4_RE = re.compile(r"(?:^|[^0-9])(\d{1,3}-\d{1,3}-\d{1,3}-\d{1,3})(?:$|[^0-9])")


def _parse_ip_literal(hostname: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(hostname)
    except ValueError:
        pass
    # Handle decimal, hex, octal, and short-form IPv4 literals accepted by resolvers.
    try:
        return ipaddress.IPv4Address(socket.inet_aton(hostname))
    except OSError:
        return None


def _is_blocked_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return is_blocked_ip(ip_obj)


def _has_blocked_embedded_dns_ip(hostname: str) -> bool:
    suffix = next((s for s in (*_WILDCARD_DNS_SUFFIXES, ".local") if hostname.endswith(s)), None)
    if suffix is None:
        return False
    prefix = hostname[: -len(suffix)].rstrip(".")
    if not prefix:
        return False
    direct = _parse_ip_literal(prefix)
    if direct is not None and _is_blocked_ip(direct):
        return True
    labels = prefix.split(".")
    for idx in range(max(0, len(labels) - 3)):
        quad_ip = _parse_ip_literal(".".join(labels[idx : idx + 4]))
        if quad_ip is not None and _is_blocked_ip(quad_ip):
            return True
    for label in labels:
        if _HEX_IPV4_LABEL_RE.fullmatch(label):
            hex_ip = _parse_ip_literal(f"0x{label}")
            if hex_ip is not None and _is_blocked_ip(hex_ip):
                return True
        for dash_match in _DASH_IPV4_RE.finditer(label):
            dash_ip = _parse_ip_literal(dash_match.group(1).replace("-", "."))
            if dash_ip is not None and _is_blocked_ip(dash_ip):
                return True
        if suffix != ".local":
            lit_ip = _parse_ip_literal(label)
            if lit_ip is not None and _is_blocked_ip(lit_ip):
                return True
    return False


def _validate_provider_base_url(
    raw_url: str | None,
    provider: AIProviderKind | None,
    *,
    resolve_dns: bool = False,
    has_auth: bool = False,
) -> str | None:
    if raw_url is None:
        return None
    cleaned = raw_url.strip()
    if not cleaned:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in cleaned):
        raise ValueError("base_url tidak boleh mengandung spasi atau karakter kontrol.")
    parsed = urllib.parse.urlparse(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError("base_url harus menggunakan skema http:// atau https://.")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("base_url memiliki nomor port yang tidak valid.") from exc
    try:
        httpx.URL(cleaned)
    except httpx.InvalidURL as exc:
        raise ValueError(f"Format base_url tidak valid: {exc}") from exc
    hostname = (parsed.hostname or "").strip().rstrip(".").lower()
    if not hostname:
        raise ValueError("base_url harus memiliki hostname yang valid.")
    if hostname in _CLOUD_METADATA_HOSTS or hostname.endswith(
        (".metadata.google.internal", ".metadata.goog")
    ):
        raise ValueError("base_url tidak boleh mengarah ke host metadata cloud.")

    ip_obj = _parse_ip_literal(hostname)
    if ip_obj is not None and _is_blocked_ip(ip_obj):
        raise ValueError("base_url tidak boleh mengarah ke alamat link-local atau unspecified.")

    if ip_obj is None and _has_blocked_embedded_dns_ip(hostname):
        raise ValueError("base_url tidak boleh mengarah ke host metadata cloud atau link-local.")

    if resolve_dns and ip_obj is None:
        try:
            addr_infos = socket.getaddrinfo(hostname, parsed.port or 443, type=socket.SOCK_STREAM)
        except OSError:
            addr_infos = []
        for info in addr_infos:
            resolved_ip = _parse_ip_literal(str(info[4][0]))
            if resolved_ip is not None and _is_blocked_ip(resolved_ip):
                raise ValueError(
                    "base_url tidak boleh mengarah ke host metadata cloud atau link-local."
                )

    is_loopback = hostname in ("localhost", "localhost.localdomain") or (
        ip_obj is not None and ip_obj.is_loopback
    )
    is_local_or_lan = (
        is_loopback or hostname.endswith(".local") or (ip_obj is not None and ip_obj.is_private)
    )
    effective_has_auth = has_auth or bool(parsed.username or parsed.password)
    if scheme == "http":
        if effective_has_auth and not is_loopback:
            raise ValueError(
                "Pengiriman kredensial Authorization melalui http:// hanya diizinkan untuk "
                "host loopback (localhost/127.0.0.1/::1); gunakan https://."
            )
        if provider not in ("ollama", "openai_compat") or not is_local_or_lan:
            raise ValueError(
                "Plaintext http:// hanya diizinkan untuk host lokal/LAN pada ollama atau "
                "openai_compat; gunakan https://."
            )
    return cleaned


def _strip_ollama_suffixes(raw_url: str) -> str:
    normalized = raw_url.rstrip("/")
    while True:
        lower = normalized.lower()
        matched = next(
            (suffix for suffix in ("/api/chat", "/api/tags", "/v1") if lower.endswith(suffix)),
            None,
        )
        if matched is None:
            return normalized
        normalized = normalized[: -len(matched)].rstrip("/")


async def check_ollama_status(
    base_url: str | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout: float = 2.0,
) -> OllamaStatusResponse:
    """Check local Ollama reachability and list installed models safely."""
    cleaned = (base_url or "").strip()
    target_raw = cleaned or _DEFAULT_BASE_URLS["ollama"]
    try:
        validated = _validate_provider_base_url(target_raw, "ollama")
    except ValueError as exc:
        return OllamaStatusResponse(
            reachable=False,
            base_url=sanitize_error_text(target_raw),
            models=(),
            error_code="invalid_url",
            message=f"URL Ollama tidak valid: {sanitize_error_text(str(exc))}",
        )
    assert validated is not None
    normalized = _strip_ollama_suffixes(validated)
    safe_base = sanitize_error_text(normalized)
    unreachable_msg = (
        f"Ollama belum terpasang atau belum berjalan di {safe_base}. "
        "Buka aplikasi Ollama atau unduh di https://ollama.com/download."
    )
    unreachable_resp = OllamaStatusResponse(
        reachable=False,
        base_url=safe_base,
        models=(),
        error_code="unreachable",
        message=unreachable_msg,
    )
    try:
        effective_transport = transport if transport is not None else PinnedDNSTransport()
        async with (
            httpx.AsyncClient(
                transport=effective_transport,
                timeout=timeout,
                follow_redirects=False,
            ) as client,
            client.stream("GET", f"{normalized}/api/tags") as resp,
        ):
            if resp.status_code != 200:
                return unreachable_resp
            content_len = resp.headers.get("content-length")
            if content_len is not None:
                try:
                    if int(content_len) > _MAX_MODELS_RESPONSE_BYTES:
                        return unreachable_resp
                except ValueError:
                    pass
            chunks: list[bytes] = []
            total_bytes = 0
            async for chunk in resp.aiter_bytes():
                total_bytes += len(chunk)
                if total_bytes > _MAX_MODELS_RESPONSE_BYTES:
                    return unreachable_resp
                chunks.append(chunk)
        payload = json.loads(b"".join(chunks))
    except httpx.InvalidURL as exc:
        return OllamaStatusResponse(
            reachable=False,
            base_url=safe_base,
            models=(),
            error_code="invalid_url",
            message=f"URL Ollama tidak valid: {sanitize_error_text(str(exc))}",
        )
    except (httpx.HTTPError, ValueError):
        return unreachable_resp

    if not isinstance(payload, dict):
        return unreachable_resp
    raw_models = payload.get("models", [])
    if not isinstance(raw_models, list):
        return unreachable_resp
    models: list[str] = []
    seen: set[str] = set()
    for item in raw_models:
        if not isinstance(item, dict):
            continue
        raw_name = item.get("name") or item.get("model")
        if isinstance(raw_name, str):
            name = raw_name.strip()
            if name and name not in seen:
                seen.add(name)
                models.append(name)

    msg = (
        f"Ollama lokal aktif di {safe_base} ({len(models)} model terpasang)."
        if models
        else f"Ollama lokal aktif di {safe_base}, tetapi belum ada model yang diunduh."
    )
    return OllamaStatusResponse(
        reachable=True,
        base_url=safe_base,
        models=tuple(models),
        error_code=None,
        message=msg,
    )


_MAX_MODELS_RESPONSE_BYTES = 2 * 1024 * 1024
_MAX_AI_RESPONSE_BYTES = 8 * 1024 * 1024


async def _read_capped_response(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    max_bytes: int = _MAX_AI_RESPONSE_BYTES,
    **kwargs: Any,
) -> httpx.Response:
    return await read_capped_response(
        client,
        method,
        url,
        max_bytes=max_bytes,
        error_prefix="AI HTTP response",
        **kwargs,
    )


_MAX_DISCOVERED_MODELS = 1000
_NON_CHAT_MODEL_SUBSTRINGS: tuple[str, ...] = (
    "embedding",
    "embed",
    "whisper",
    "tts",
    "orpheus",
    "dall-e",
    "gpt-image",
    "imagen",
    "flux",
    "moderation",
    "prompt-guard",
    "safeguard",
)


def provider_requires_api_key(
    provider: AIProviderKind,
    base_url: str | None = None,
) -> bool:
    """Return True if the provider/endpoint requires an API key credential."""
    if provider == "ollama":
        return False
    if provider == "openai_compat":
        raw = (base_url or "").strip()
        if not raw:
            return True
        return not is_local_base_url(raw)
    return True


def _normalize_openai_compat_base(validated_url: str) -> str:
    parts = urllib.parse.urlsplit(validated_url.strip())
    clean_path = parts.path.rstrip("/")
    if clean_path.lower().endswith("/chat/completions"):
        clean_path = clean_path[: -len("/chat/completions")].rstrip("/")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, clean_path, parts.query, ""))


def _append_url_path(base_url: str, suffix: str) -> str:
    parts = urllib.parse.urlsplit(base_url)
    clean_path = parts.path.rstrip("/")
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, f"{clean_path}{suffix}", parts.query, "")
    )


def resolve_openai_compat_models_urls(validated_url: str) -> list[str]:
    """Return candidate `/models` URLs for an OpenAI-compatible base URL."""
    norm_base = _normalize_openai_compat_base(validated_url)
    parsed_path = urllib.parse.urlsplit(norm_base).path.strip("/")
    if not parsed_path:
        return [
            _append_url_path(norm_base, "/v1/models"),
            _append_url_path(norm_base, "/models"),
        ]
    return [_append_url_path(norm_base, "/models")]


def resolve_openai_compat_chat_url(validated_url: str) -> str:
    """Return the `/chat/completions` URL for an OpenAI-compatible base URL."""
    parts = urllib.parse.urlsplit(validated_url.strip())
    clean_path = parts.path.rstrip("/")
    if clean_path.lower().endswith("/chat/completions"):
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, clean_path, parts.query, ""))
    if not clean_path.strip("/"):
        return urllib.parse.urlunsplit(
            (parts.scheme, parts.netloc, "/v1/chat/completions", parts.query, "")
        )
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, f"{clean_path}/chat/completions", parts.query, "")
    )


async def fetch_openai_compat_models(
    base_url: str | None,
    api_key: str | SecretStr | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Fetch and filter chat-capable model IDs from an OpenAI-compatible `/models` endpoint."""
    raw_secret = api_key.get_secret_value() if isinstance(api_key, SecretStr) else (api_key or "")
    secret = raw_secret.strip()

    raw_base = (base_url or "").strip()
    if not raw_base:
        return {
            "ok": False,
            "models": [],
            "detail": "Alamat server (base_url) wajib diisi.",
        }

    try:
        validated = _validate_provider_base_url(raw_base, "openai_compat", has_auth=bool(secret))
    except ValueError as exc:
        return {
            "ok": False,
            "models": [],
            "detail": sanitize_error_text(str(exc), secret) or "Alamat server tidak valid.",
        }
    if validated is None:
        return {
            "ok": False,
            "models": [],
            "detail": "Alamat server (base_url) wajib diisi.",
        }

    urls = resolve_openai_compat_models_urls(validated)
    headers: dict[str, str] = {}
    if secret:
        headers["Authorization"] = f"Bearer {secret}"

    status_code = 0
    raw_bytes = b""
    try:
        effective_transport = transport if transport is not None else PinnedDNSTransport()
        async with httpx.AsyncClient(
            transport=effective_transport,
            timeout=timeout,
            follow_redirects=False,
        ) as client:
            for idx, url in enumerate(urls):
                async with client.stream("GET", url, headers=headers) as resp:
                    status_code = resp.status_code
                    if status_code == 404 and idx + 1 < len(urls):
                        continue
                    if 300 <= status_code < 400:
                        return {
                            "ok": False,
                            "models": [],
                            "detail": "Redirect HTTP tidak diizinkan saat mengambil daftar model.",
                        }
                    content_len = resp.headers.get("content-length")
                    if content_len is not None:
                        try:
                            if int(content_len) > _MAX_MODELS_RESPONSE_BYTES:
                                return {
                                    "ok": False,
                                    "models": [],
                                    "detail": "Respons daftar model melebihi batas 2 MB.",
                                }
                        except ValueError:
                            pass
                    chunks: list[bytes] = []
                    total_bytes = 0
                    async for chunk in resp.aiter_bytes():
                        total_bytes += len(chunk)
                        if total_bytes > _MAX_MODELS_RESPONSE_BYTES:
                            return {
                                "ok": False,
                                "models": [],
                                "detail": "Respons daftar model melebihi batas 2 MB.",
                            }
                        chunks.append(chunk)
                    raw_bytes = b"".join(chunks)
                    break
    except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPError):
        return {
            "ok": False,
            "models": [],
            "detail": "Gagal menghubungi server model. Periksa alamat server atau koneksi.",
        }

    if status_code in (401, 403):
        return {
            "ok": False,
            "models": [],
            "detail": f"Autentikasi ditolak server (HTTP {status_code}). Periksa API key Anda.",
        }
    if status_code != 200:
        return {
            "ok": False,
            "models": [],
            "detail": f"Server mengembalikan HTTP {status_code} saat memuat daftar model.",
        }

    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {
            "ok": False,
            "models": [],
            "detail": "Format respons daftar model bukan JSON yang valid.",
        }

    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        return {
            "ok": False,
            "models": [],
            "detail": "Format respons daftar model tidak sesuai standar OpenAI (/models).",
        }

    discovered: set[str] = set()
    for item in payload["data"]:
        if len(discovered) >= _MAX_DISCOVERED_MODELS:
            break
        if not isinstance(item, dict):
            continue
        if item.get("available") is False:
            continue
        raw_id = item.get("id")
        if not isinstance(raw_id, str):
            continue
        model_id = raw_id.strip()
        if not model_id:
            continue
        lower_id = model_id.lower()
        if any(sub in lower_id for sub in _NON_CHAT_MODEL_SUBSTRINGS):
            continue
        discovered.add(model_id)

    models = sorted(discovered)
    detail = (
        f"Ditemukan {len(models)} model chat."
        if models
        else "Terhubung, tetapi tidak ada model chat yang ditemukan."
    )
    return {"ok": True, "models": models, "detail": detail}


async def test_provider_api_key(
    provider: AIProviderKind,
    api_key: str | SecretStr | None,
    *,
    base_url: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout: float = 6.0,
) -> dict[str, Any]:
    """Validate an AI provider API key using a lightweight 0-token metadata endpoint."""
    raw_secret = api_key.get_secret_value() if isinstance(api_key, SecretStr) else (api_key or "")
    secret = raw_secret.strip()

    if provider == "ollama":
        t0 = time.monotonic()
        ollama_res = await check_ollama_status(
            base_url,
            transport=transport,
            timeout=timeout,
        )
        latency_ms = max(0, round((time.monotonic() - t0) * 1000.0))
        if ollama_res.reachable:
            st_code: int | None = 200
            st_label = "valid"
        elif ollama_res.error_code == "invalid_url":
            st_code = None
            st_label = "error"
        else:
            st_code = None
            st_label = "unreachable"
        return {
            "valid": ollama_res.reachable,
            "status": st_label,
            "status_code": st_code,
            "detail": ollama_res.message,
            "latency_ms": latency_ms,
        }

    explicit_base = (base_url or "").strip() if provider in ("ollama", "openai_compat") else ""
    raw_base = explicit_base or _DEFAULT_BASE_URLS[provider]
    try:
        validated = _validate_provider_base_url(raw_base, provider, has_auth=bool(secret))
    except ValueError as exc:
        return {
            "valid": False,
            "status": "error",
            "status_code": None,
            "detail": sanitize_error_text(str(exc), secret),
            "latency_ms": 0,
        }
    assert validated is not None

    if not secret and provider_requires_api_key(provider, explicit_base or None):
        return {
            "valid": False,
            "status": "invalid",
            "status_code": None,
            "detail": "API key tidak boleh kosong.",
            "latency_ms": 0,
        }

    norm_base = validated.rstrip("/")
    headers: dict[str, str] = {}
    urls: list[str]
    if provider == "gemini":
        headers["x-goog-api-key"] = secret
        urls = [f"{norm_base}/models?pageSize=1"]
    elif provider == "openrouter":
        headers["Authorization"] = f"Bearer {secret}"
        headers["HTTP-Referer"] = "https://github.com/isyanpcr/LokaRPG"
        headers["X-Title"] = "LokaRPG"
        urls = [f"{norm_base}/key", f"{norm_base}/models"]
    else:
        if secret:
            headers["Authorization"] = f"Bearer {secret}"
        urls = resolve_openai_compat_models_urls(validated)

    max_probe_body_bytes = 64 * 1024
    t0 = time.monotonic()
    code: int | None = None
    body_text = ""
    try:
        effective_transport = transport if transport is not None else PinnedDNSTransport()
        async with httpx.AsyncClient(
            transport=effective_transport,
            timeout=timeout,
            follow_redirects=False,
        ) as client:
            for idx, url in enumerate(urls):
                async with client.stream("GET", url, headers=headers) as stream_resp:
                    code = stream_resp.status_code
                    if code == 404 and idx + 1 < len(urls):
                        continue
                    if code not in (200, 429):
                        buf = bytearray()
                        async for chunk in stream_resp.aiter_bytes():
                            remaining = max_probe_body_bytes - len(buf)
                            if remaining <= 0:
                                break
                            buf.extend(chunk[:remaining])
                            if len(buf) >= max_probe_body_bytes:
                                break
                        body_text = bytes(buf).decode("utf-8", errors="replace")
                    break
    except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPError) as exc:
        latency_ms = max(0, round((time.monotonic() - t0) * 1000.0))
        return {
            "valid": False,
            "status": "unreachable",
            "status_code": None,
            "detail": sanitize_error_text(str(exc), secret) or "Koneksi provider gagal.",
            "latency_ms": latency_ms,
        }

    latency_ms = max(0, round((time.monotonic() - t0) * 1000.0))
    assert code is not None
    if code == 200:
        return {
            "valid": True,
            "status": "valid",
            "status_code": 200,
            "detail": "API key valid.",
            "latency_ms": latency_ms,
        }
    if code == 429:
        return {
            "valid": True,
            "status": "rate_limited",
            "status_code": 429,
            "detail": "API key valid, tetapi sedang terkena batas laju (HTTP 429).",
            "latency_ms": latency_ms,
        }

    if _is_auth_key_error(code, body_text):
        return {
            "valid": False,
            "status": "invalid",
            "status_code": code,
            "detail": f"API key tidak valid atau ditolak (HTTP {code}).",
            "latency_ms": latency_ms,
        }

    return {
        "valid": False,
        "status": "error",
        "status_code": code,
        "detail": f"Server mengembalikan HTTP {code}.",
        "latency_ms": latency_ms,
    }


_EXTRA_PARAMS_MAX_BYTES = 8192
_EXTRA_PARAMS_MAX_DEPTH = 4
_EXTRA_PARAMS_MAX_KEYS = 32
_EXTRA_PARAMS_PROTECTED_KEYS: frozenset[str] = frozenset(
    {
        "model",
        "messages",
        "prompt",
        "input",
        "stream",
        "api_key",
        "headers",
        "base_url",
        "url",
        "timeout",
        "tools",
        "tool_choice",
        "functions",
        "contents",
        "systeminstruction",
        "generationconfig",
        "options",
    }
)
_SAFE_EXTRA_SECRET_SUBSTRINGS: tuple[str, ...] = (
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
_SAFE_EXTRA_EXACT_SECRET_KEYS: frozenset[str] = frozenset(
    {
        "token",
        "authorization",
        "bearer",
        "cookie",
        "set_cookie",
        "x_auth_token",
    }
)
_SAFE_EXTRA_TOKEN_KEYS: frozenset[str] = frozenset(
    {
        "max_tokens",
        "max_output_tokens",
        "max_completion_tokens",
        "prompt_tokens",
        "completion_tokens",
        "token_limit",
        "token_budget",
        "tokens_per_minute",
    }
)


def _measure_extra_params_shape(value: Any, depth: int = 1) -> tuple[int, int]:
    if isinstance(value, dict):
        max_depth = depth
        total_keys = len(value)
        for k, v in value.items():
            if not isinstance(k, str):
                raise TypeError("Semua kunci extra_params harus berupa string.")
            child_depth, child_keys = _measure_extra_params_shape(v, depth + 1)
            max_depth = max(max_depth, child_depth)
            total_keys += child_keys
        return max_depth, total_keys
    if isinstance(value, list):
        max_depth = depth
        total_keys = 0
        for item in value:
            child_depth, child_keys = _measure_extra_params_shape(item, depth + 1)
            max_depth = max(max_depth, child_depth)
            total_keys += child_keys
        return max_depth, total_keys
    return depth - 1, 0


def _is_safe_storage_key(key: str) -> bool:
    normalized = key.strip().lower().replace("-", "_")
    if normalized in _SAFE_EXTRA_TOKEN_KEYS:
        return True
    if normalized in _SAFE_EXTRA_EXACT_SECRET_KEYS:
        return False
    if any(sub in normalized for sub in _SAFE_EXTRA_SECRET_SUBSTRINGS):
        return False
    return not ("token" in normalized and not normalized.endswith("_tokens"))


def _sanitize_extra_params_for_storage(
    value: Any,
    secret_value: str | None = None,
    extra_secrets: Iterable[str] | None = None,
) -> Any:
    secrets = tuple(extra_secrets) if extra_secrets is not None else None
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if not _is_safe_storage_key(key_str):
                continue
            out[key_str] = _sanitize_extra_params_for_storage(v, secret_value, secrets)
        return out
    if isinstance(value, list):
        return [_sanitize_extra_params_for_storage(item, secret_value, secrets) for item in value]
    if isinstance(value, (bytes, bytearray, memoryview)):
        decoded = bytes(value).decode("utf-8", errors="ignore")
        return sanitize_error_text(decoded, secret_value, extra_secrets=secrets)
    if isinstance(value, str):
        return sanitize_error_text(value, secret_value, extra_secrets=secrets)
    return value


def merge_extra_params(
    core_payload: dict[str, Any],
    extra_params: dict[str, Any] | None,
    *,
    has_json_schema: bool,
) -> dict[str, Any]:
    """Merge user extra parameters while protecting core fields and safe tuning overrides."""
    if not extra_params:
        return dict(core_payload)
    blocked = _EXTRA_PARAMS_PROTECTED_KEYS | ({"response_format"} if has_json_schema else set())
    sanitized = {
        k: v
        for k, v in extra_params.items()
        if isinstance(k, str) and k.strip().lower() not in blocked
    }
    merged = {**sanitized, **core_payload}
    for k, v in sanitized.items():
        lk = k.strip().lower()
        if lk not in _EXTRA_PARAMS_USER_OVERRIDABLE_KEYS:
            continue
        if k != lk:
            merged.pop(k, None)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        fval = float(v)
        if not math.isfinite(fval):
            continue
        if lk in ("max_tokens", "max_completion_tokens"):
            if not isinstance(v, int) or v < 1:
                continue
            merged[lk] = v
            conflict = "max_tokens" if lk == "max_completion_tokens" else "max_completion_tokens"
            for existing_k in [ek for ek in merged if ek.strip().lower() == conflict]:
                merged.pop(existing_k, None)
        elif lk == "temperature":
            if not (0.0 <= fval <= 2.0):
                continue
            merged[lk] = fval
    return merged


class AIProviderConfig(BaseModel):
    """Validated configuration for cloud or local Ollama AI providers."""

    model_config = ConfigDict(frozen=True)

    provider: AIProviderKind
    model_id: str
    billing_tier: BillingTier = "free"
    api_key: SecretStr | None = None
    api_keys: tuple[SecretStr, ...] = ()
    base_url: str | None = None
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    concurrency: int | None = Field(default=None, ge=1)
    timeout_seconds: float | None = Field(default=None, gt=0.0)
    output_format: AIOutputFormat = "auto"
    rpm_limit: int | None = Field(default=None, ge=0)
    tpm_limit: int | None = Field(default=None, ge=0)
    extra_params: dict[str, Any] = Field(default_factory=dict)
    use_batch_api: bool = False

    @field_validator("extra_params")
    @classmethod
    def _validate_extra_params(cls, value: dict[str, Any]) -> dict[str, Any]:
        try:
            max_depth, total_keys = _measure_extra_params_shape(value, depth=1)
        except TypeError as exc:
            raise ValueError(str(exc)) from exc
        if total_keys > _EXTRA_PARAMS_MAX_KEYS:
            raise ValueError(
                f"extra_params melebihi batas maksimal {_EXTRA_PARAMS_MAX_KEYS} kunci."
            )
        if max_depth > _EXTRA_PARAMS_MAX_DEPTH:
            raise ValueError(
                f"extra_params melebihi batas kedalaman nesting {_EXTRA_PARAMS_MAX_DEPTH}."
            )
        try:
            encoded = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise ValueError(f"extra_params harus dapat diserialisasi sebagai JSON: {exc}") from exc
        if len(encoded) > _EXTRA_PARAMS_MAX_BYTES:
            raise ValueError(f"extra_params melebihi batas ukuran {_EXTRA_PARAMS_MAX_BYTES} byte.")
        return value

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, value: str | None, info: ValidationInfo) -> str | None:
        provider = info.data.get("provider") if info.data else None
        has_auth = False
        if info.data:
            raw_key = info.data.get("api_key")
            if (isinstance(raw_key, SecretStr) and raw_key.get_secret_value().strip()) or (
                isinstance(raw_key, str) and raw_key.strip()
            ):
                has_auth = True
            if not has_auth:
                for key_item in info.data.get("api_keys") or ():
                    val = (
                        key_item.get_secret_value()
                        if isinstance(key_item, SecretStr)
                        else str(key_item)
                    )
                    if val.strip():
                        has_auth = True
                        break
        return _validate_provider_base_url(value, provider, has_auth=has_auth)

    def resolved_rpm_limit(self) -> int | None:
        """Return effective requests-per-minute limit (0 overrides to unlimited)."""
        if self.rpm_limit is not None:
            return None if self.rpm_limit == 0 else self.rpm_limit
        if is_local_openai_compat(self.provider, self.base_url):
            return None
        default_rpm = DEFAULT_RATE_LIMITS_BY_PROVIDER[self.provider][0]
        if default_rpm is not None and default_rpm <= 1000:
            if self.provider == "gemini":
                bare_model = self.model_id.strip().lower().split("/", 1)[-1]
                base_rpm = 150 if self.billing_tier == "paid" else default_rpm
                if bare_model.startswith("gemma-4-"):
                    return min(base_rpm, 25)
                if self.billing_tier == "free" and bare_model in (
                    "gemini-3.6-flash",
                    "gemini-3.8-flash",
                ):
                    return min(base_rpm, 4)
                return base_rpm
            if (
                self.provider == "openrouter"
                and default_rpm == 18
                and is_paid_tier_config(
                    self.provider, self.model_id, billing_tier=self.billing_tier
                )
            ):
                return 120
        return default_rpm

    def resolved_tpm_limit(self) -> int | None:
        """Return effective tokens-per-minute limit (0 overrides to unlimited)."""
        if self.tpm_limit is not None:
            return None if self.tpm_limit == 0 else self.tpm_limit
        if self.provider == "gemini":
            bare_model = self.model_id.strip().lower().split("/", 1)[-1]
            if bare_model.startswith("gemma-4-"):
                return 16_000
            if self.billing_tier == "paid":
                return 2_000_000
        return DEFAULT_RATE_LIMITS_BY_PROVIDER[self.provider][1]

    def resolved_concurrency(self) -> int:
        """Return safe worker concurrency (Ollama and local openai_compat default to 1)."""
        if self.concurrency is not None:
            return self.concurrency
        if self.provider == "ollama" or is_local_openai_compat(self.provider, self.base_url):
            return 1
        return (
            6
            if is_paid_tier_config(
                self.provider,
                self.model_id,
                billing_tier=self.billing_tier,
                base_url=self.base_url,
            )
            else 3
        )

    def resolved_timeout(self) -> float:
        """Return per-request HTTP timeout in seconds."""
        if self.timeout_seconds is not None:
            return self.timeout_seconds
        if self.provider == "ollama" or is_local_openai_compat(self.provider, self.base_url):
            return 120.0
        return 60.0

    def resolved_base_url(self) -> str:
        """Return normalized endpoint base URL without trailing slash."""
        raw = self.base_url or _DEFAULT_BASE_URLS[self.provider]
        if self.provider == "ollama":
            return _strip_ollama_suffixes(raw)
        return raw.rstrip("/")

    def resolved_api_keys(self) -> tuple[SecretStr, ...]:
        """Return deduplicated API keys combining `api_key` and `api_keys`."""
        out: list[SecretStr] = []
        seen: set[str] = set()
        candidates: list[SecretStr] = []
        if self.api_key is not None:
            candidates.append(self.api_key)
        candidates.extend(self.api_keys)
        for cand in candidates:
            val = cand.get_secret_value().strip()
            if val and val not in seen:
                seen.add(val)
                out.append(cand if val == cand.get_secret_value() else SecretStr(val))
        return tuple(out)

    def to_safe_config(self) -> dict[str, Any]:
        """Serialize non-secret provider metadata cleanly for SQLite job logs."""
        secret_vals = [k.get_secret_value() for k in self.resolved_api_keys()]
        first_secret = secret_vals[0] if secret_vals else None
        safe_extra = _sanitize_extra_params_for_storage(
            self.extra_params,
            first_secret,
            extra_secrets=secret_vals,
        )
        return {
            "provider": self.provider,
            "model_id": self.model_id,
            "billing_tier": self.billing_tier,
            "base_url": sanitize_error_text(
                _strip_url_secrets(self.resolved_base_url()),
                first_secret,
                extra_secrets=secret_vals,
            ),
            "temperature": self.temperature,
            "concurrency": self.resolved_concurrency(),
            "timeout_seconds": self.resolved_timeout(),
            "output_format": self.output_format,
            "auth_configured": bool(self.resolved_api_keys()),
            "extra_params": safe_extra,
        }


@dataclass(frozen=True)
class BatchSizingProfile:
    """Provider- and model-aware batch sizing limits without reducing prompt context."""

    max_batch_items: int
    max_batch_tokens: int
    micro_scene_max_items: int
    ai_chunk_items: int


def recommended_batch_sizing(
    config: AIProviderConfig,
    source_lang: str = "en",
) -> BatchSizingProfile:
    """Return provider-aware batch sizing defaults balancing RPD efficiency and safety."""
    lower_model = config.model_id.strip().lower()
    bare_model = lower_model.split("/", 1)[-1]
    is_gemma = bare_model.startswith("gemma-") or lower_model.startswith("gemma4:")
    if (
        is_gemma
        or config.provider in ("groq", "ollama")
        or is_local_openai_compat(config.provider, getattr(config, "base_url", None))
    ):
        return BatchSizingProfile(
            max_batch_items=20,
            max_batch_tokens=2000,
            micro_scene_max_items=15,
            ai_chunk_items=160,
        )
    if config.provider == "gemini":
        if source_lang == "ja":
            return BatchSizingProfile(
                max_batch_items=50,
                max_batch_tokens=4000,
                micro_scene_max_items=50,
                ai_chunk_items=200,
            )
        return BatchSizingProfile(
            max_batch_items=35,
            max_batch_tokens=4000,
            micro_scene_max_items=35,
            ai_chunk_items=175,
        )
    return BatchSizingProfile(
        max_batch_items=30,
        max_batch_tokens=3500,
        micro_scene_max_items=30,
        ai_chunk_items=160,
    )


def resolved_rpd_limit(config: AIProviderConfig) -> int | None:
    """Return known free-tier requests-per-day quota, or None when unlimited/unknown."""
    if config.provider == "ollama" or config.billing_tier == "paid":
        return None
    if config.billing_tier == "free":
        bare_model = config.model_id.strip().lower().split("/", 1)[-1]
        if config.provider == "groq":
            return 1000
        if config.provider == "gemini":
            if bare_model in ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite"):
                return 500
            if bare_model in ("gemini-3.6-flash", "gemini-3.8-flash"):
                return 20
            if bare_model.startswith("gemma-4-"):
                return 14400
    return None


class AIChatResult(BaseModel):
    """Normalized provider chat completion result including safety signals."""

    model_config = ConfigDict(frozen=True)

    text: str
    refused: bool = False
    truncated: bool = False
    refusal_reason: str | None = None
    refusal_detail: str = ""
    input_tokens: int = 0
    output_tokens: int = 0


_GEMINI_FLASH_3_OR_4_RE = re.compile(r"^gemini-[34](?:[.\d]*)-flash(?:$|[.\-:])")
_OPENROUTER_REASONING_DISABLE_RE = re.compile(
    r"^(?:"
    r"qwen/qwen3"
    r"|google/gemini-2\.5-flash"
    r"|google/gemini-3[.\d]*-flash"
    r"|google/gemma-4"
    r"|deepseek/deepseek-v4-flash"
    r"|tencent/hy4"
    r"|openrouter/free"
    r")(?:$|[.\-:])"
)
_GROQ_QWEN3_RE = re.compile(r"^qwen/qwen3(?:$|[.\-:])")
_OPENAI_COMPAT_QWEN3_RE = re.compile(
    r"(?:^|[/:_-])qwen[-_]?3(?:\.\d+)?(?:$|[/:_-])",
    re.IGNORECASE,
)
_THINKING_PARAM_ERR_RE = re.compile(
    r"(?:thinking(?:_?(?:config|level|budget))?|enable_thinking|chat_template_kwargs"
    r"|reasoning(?:[._](?:enabled|effort))?|include_reasoning)",
    re.IGNORECASE,
)
_OLLAMA_THINK_PARAM_ERR_RE = re.compile(
    r"(?:[\"']think[\"']\s*(?:is\s+)?(?:not\s+supported|unsupported|unknown|invalid)"
    r"|(?:unknown|invalid|unsupported)\s+(?:field|parameter|argument|option)\s+[\"']think[\"']"
    r"|does\s+not\s+support\s+think\b)",
    re.IGNORECASE,
)

_MAX_THINKING_CACHE_ENTRIES = 256
_MODULE_THINKING_PARAM_UNSUPPORTED: set[tuple[str, str]] = set()
_MODULE_THINKING_PARAM_LOCK = threading.Lock()


def clear_thinking_param_unsupported_cache() -> None:
    """Clear the process-wide cache of models that rejected thinking suppression params."""
    with _MODULE_THINKING_PARAM_LOCK:
        _MODULE_THINKING_PARAM_UNSUPPORTED.clear()


def is_gemini_3_or_4(model_id: str) -> bool:
    """Return True for Gemini 3 / Gemini 4 families where sampling params must be omitted."""
    lower = model_id.strip().lower()
    bare = lower.split("/", 1)[-1]
    return bare.startswith(("gemini-3", "gemini-4"))


def resolve_thinking_suppression(
    provider: AIProviderKind,
    model_id: str,
) -> tuple[str, Any] | None:
    """Return `(payload_path, value)` to suppress thinking tokens, or None if unsupported."""
    lower_model = model_id.strip().lower()
    bare_model = lower_model.split("/", 1)[-1]

    if provider == "gemini":
        if bare_model.startswith("gemini-2.5-flash") and "gemini-2.5-pro" not in bare_model:
            return ("generationConfig.thinkingConfig", {"thinkingBudget": 0})
        if _GEMINI_FLASH_3_OR_4_RE.match(bare_model) or bare_model.startswith("gemma-4"):
            return ("generationConfig.thinkingConfig", {"thinkingLevel": "minimal"})
        return None

    if provider == "openrouter":
        if _OPENROUTER_REASONING_DISABLE_RE.match(lower_model):
            return ("reasoning", {"enabled": False})
        return None

    if provider == "groq":
        if _GROQ_QWEN3_RE.match(lower_model):
            return ("reasoning_effort", "none")
        if lower_model.startswith("openai/gpt-oss-"):
            return ("reasoning_effort", "low")
        return None

    if provider == "deepseek":
        if "deepseek-flash" in lower_model:
            return ("thinking", {"type": "disabled"})
        return None

    if provider == "openai_compat":
        if is_gpt6_luna_model(lower_model):
            return ("reasoning_effort", "none")
        if is_openai_reasoning_model(lower_model):
            return ("reasoning_effort", "low")
        if _OPENAI_COMPAT_QWEN3_RE.search(lower_model) is not None:
            return ("chat_template_kwargs", {"enable_thinking": False})
        return None

    if provider == "ollama":
        if is_thinking_ollama_model(model_id):
            return ("think", False)
        return None

    return None


def _is_thinking_param_error(resp: httpx.Response, provider: AIProviderKind) -> bool:
    if resp.status_code not in (400, 422):
        return False
    parts = [resp.text]
    err = _unwrap_error_payload(resp)
    if err is not None:
        for field in ("message", "detail", "param", "code", "type", "status"):
            val = err.get(field)
            if val:
                parts.append(str(val))
    joined = " ".join(parts)
    if _THINKING_PARAM_ERR_RE.search(joined) is not None:
        return True
    return provider == "ollama" and _OLLAMA_THINK_PARAM_ERR_RE.search(joined) is not None


def _strip_thinking_param(body: dict[str, Any], provider: AIProviderKind) -> bool:
    if provider == "gemini":
        gen_cfg = body.get("generationConfig")
        if isinstance(gen_cfg, dict) and "thinkingConfig" in gen_cfg:
            gen_cfg.pop("thinkingConfig", None)
            if not gen_cfg:
                body.pop("generationConfig", None)
            return True
        return False
    if provider == "ollama":
        return body.pop("think", None) is not None
    removed = False
    for key in (
        "thinking",
        "reasoning",
        "reasoning_effort",
        "include_reasoning",
        "enable_thinking",
        "chat_template_kwargs",
    ):
        if key in body:
            body.pop(key, None)
            removed = True
    return removed


def is_translategemma(model_id: str) -> bool:
    """Return True if the target model is an Ollama translategemma adapter."""
    return "translategemma" in model_id.strip().lower()


def is_thinking_ollama_model(model_id: str) -> bool:
    """Return True for Ollama reasoning families that need `think: false` suppression."""
    lower = model_id.strip().lower()
    return any(
        tok in lower for tok in ("qwen3", "gemma4", "deepseek-r1", "qwq", "gpt-oss", "magistral")
    )


_UNCLOSED_THINK_TAIL_RE = re.compile(r"(?:^|\n)[ \t]*<think>.*$", re.IGNORECASE | re.DOTALL)
_PREFILLED_THINK_CLOSE_RE = re.compile(r"</think>", re.IGNORECASE)


def strip_think_blocks(text: str) -> str:
    """Strip closed, prefilled, and unclosed `<think>` blocks emitted by reasoning models."""
    cleaned = _THINK_BLOCK_RE.sub("", text)
    if _PREFILLED_THINK_CLOSE_RE.search(cleaned) is not None:
        parts = _PREFILLED_THINK_CLOSE_RE.split(cleaned)
        cleaned = parts[-1]
    if "<think>" in cleaned.lower():
        cleaned = _UNCLOSED_THINK_TAIL_RE.sub("", cleaned)
    return cleaned.strip()


def _extract_message_content_text(raw_content: Any) -> str:
    """Extract plain text from string or structured content-part arrays, skipping thinking parts."""
    if isinstance(raw_content, str):
        return strip_think_blocks(raw_content)
    if isinstance(raw_content, list):
        chunks: list[str] = []
        for block in raw_content:
            if isinstance(block, str):
                chunks.append(block)
                continue
            if not isinstance(block, dict):
                continue
            block_type = str(block.get("type") or "").strip().lower()
            if block_type in ("thinking", "reasoning", "thought", "redacted_thinking"):
                continue
            if block_type in ("", "text", "output_text"):
                val = block.get("text")
                if isinstance(val, str):
                    chunks.append(val)
        return strip_think_blocks("".join(chunks))
    return ""


def strip_code_fences(text: str) -> str:
    """Strip think blocks and surrounding markdown code fences from model text."""
    cleaned = strip_think_blocks(text).strip()
    return _CODE_FENCE_RE.sub("", cleaned).strip()


def detect_textual_refusal(text: str) -> str | None:
    """Return refusal reason if output begins with an AI refusal boilerplate phrase."""
    match = _TEXT_REFUSAL_RE.match(text or "")
    if match is None:
        return None
    return "soft_textual_refusal"


def is_ollama_thought_leak_or_schema_mismatch(
    text: str,
    *,
    expected_root_key: str = "translations",
) -> bool:
    """Return True when Ollama think:false+format returns {"thought": ...} or wrong schema."""
    cleaned = strip_code_fences(text)
    if not cleaned:
        return True
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        return True
    if not isinstance(parsed, dict):
        return True
    if expected_root_key in parsed and isinstance(parsed.get(expected_root_key), list):
        return False
    if "thought" in parsed and expected_root_key not in parsed:
        return True
    return not ("id" in parsed and "text" in parsed)


def extract_json_object_from_text(
    text: str,
    *,
    expected_root_key: str = "translations",
) -> str | None:
    """Recover the first valid JSON object matching the expected root key from free text."""
    cleaned = strip_code_fences(text)
    if not cleaned:
        return None
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict) and (
            (expected_root_key in parsed and isinstance(parsed.get(expected_root_key), list))
            or ("id" in parsed and "text" in parsed)
        ):
            return cleaned
    except json.JSONDecodeError:
        pass
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(cleaned):
        if ch != "{":
            continue
        try:
            obj, end = decoder.raw_decode(cleaned, idx)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and (
            (expected_root_key in obj and isinstance(obj.get(expected_root_key), list))
            or ("id" in obj and "text" in obj)
        ):
            return cleaned[idx:end]
    return None


def _strip_url_secrets(raw_url: str) -> str:
    parsed = urllib.parse.urlsplit(raw_url)
    if not parsed.scheme or not parsed.netloc:
        return raw_url
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if port is not None else host
    return urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))


def _safe_token_int(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, float) and not math.isfinite(value):
        return 0
    try:
        num = int(value)
    except (ValueError, TypeError, OverflowError):
        return 0
    return max(0, num)


def _extract_gemini_usage_tokens(data: dict[str, Any]) -> tuple[int, int]:
    usage = data.get("usageMetadata") if isinstance(data.get("usageMetadata"), dict) else {}
    in_toks = _safe_token_int(usage.get("promptTokenCount"))
    thoughts_toks = _safe_token_int(usage.get("thoughtsTokenCount"))
    out_toks = _safe_token_int(usage.get("candidatesTokenCount")) + thoughts_toks
    return in_toks, out_toks


def _extract_openai_usage_tokens(data: dict[str, Any]) -> tuple[int, int]:
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    in_tok_raw = (
        usage.get("prompt_tokens")
        if usage.get("prompt_tokens") is not None
        else usage.get("input_tokens")
    )
    out_tok_raw = (
        usage.get("completion_tokens")
        if usage.get("completion_tokens") is not None
        else usage.get("output_tokens")
    )
    return _safe_token_int(in_tok_raw), _safe_token_int(out_tok_raw)


def sanitize_error_text(
    text: str,
    secret_value: str | None = None,
    extra_secrets: Iterable[str] | None = None,
) -> str:
    """Redact API keys and auth tokens from diagnostics or error strings."""
    cleaned = text
    sentinel = "\x00__LOKA_REDACTED__\x00"
    while sentinel in cleaned:
        sentinel = f"{sentinel}\x00"

    combined_secrets: set[str] = set()
    if secret_value and len(secret_value) >= 4:
        combined_secrets.add(secret_value)
    if extra_secrets is not None:
        combined_secrets.update(s for s in extra_secrets if s and len(s) >= 4)
    for item in sorted(combined_secrets, key=len, reverse=True):
        cleaned = cleaned.replace(item, sentinel)
        encoded = urllib.parse.quote(item, safe="")
        if encoded != item:
            cleaned = cleaned.replace(encoded, sentinel)
    cleaned = _URL_USERINFO_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2) or ''}{sentinel}@",
        cleaned,
    )
    cleaned = _BEARER_REDACTED_TAIL_RE.sub(r"\1", cleaned)
    cleaned = _SECRET_TOKEN_RE.sub(sentinel, cleaned)
    cleaned = _QUERY_TOKEN_RE.sub(lambda m: f"{m.group(1)}{sentinel}", cleaned)
    cleaned = _HEADER_KV_RE.sub(lambda m: f"{m.group(1)}{sentinel}", cleaned)
    return cleaned.replace(sentinel, "[REDACTED]")


_GEMINI_MODEL_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def _validate_gemini_model_id(model_id: str) -> str:
    if _GEMINI_MODEL_ID_RE.fullmatch(model_id) is None or ".." in model_id:
        raise ValueError(f"Gemini model_id tidak valid: {model_id!r}")
    return model_id


def _lookup_pricing(
    provider: AIProviderKind,
    model_id: str,
    *,
    base_url: str | None = None,
    as_of: date | None = None,
) -> _ModelPricing:
    if provider == "ollama" or is_local_openai_compat(provider, base_url):
        return _PROVIDER_DEFAULT_PRICING["ollama"]
    eff_date = as_of if as_of is not None else datetime.now(UTC).date()
    lower = model_id.lower()
    if ":free" in lower or lower in ("openrouter/free", "gemma-4-31b-it", "gemma-4-26b-a4b-it"):
        return _ModelPricing(0.0, 0.0, 0.0, 0.0, cache_hit_factor=1.0)
    if "gemini-3.6-flash" in lower or "gemini-3.8-flash" in lower:
        rate_2x = eff_date >= GEMINI_2027_RATE_HIKE_DATE
        write_surcharge = 1.25 if eff_date >= GEMINI_2027_CACHE_WRITE_SURCHARGE_DATE else 1.0
        in_rate = 1.50 if rate_2x else 0.75
        out_rate = 7.50 if rate_2x else 3.75
        return _ModelPricing(
            in_rate,
            out_rate,
            in_rate,
            out_rate,
            cache_hit_factor=0.25,
            min_cache_tokens=4096,
            cache_write_factor=write_surcharge,
        )
    if "gemini-3.5-flash-lite" in lower or "gemini-3.1-flash-lite" in lower:
        write_surcharge = 1.25 if eff_date >= GEMINI_2027_CACHE_WRITE_SURCHARGE_DATE else 1.0
        return _ModelPricing(
            0.30,
            2.50,
            0.30,
            2.50,
            cache_hit_factor=0.25,
            min_cache_tokens=4096,
            cache_write_factor=write_surcharge,
        )
    if "gemini-2.5-flash-lite" in lower:
        return _ModelPricing(0.10, 0.40, 0.10, 0.40, cache_hit_factor=0.25)
    if "deepseek-flash" in lower:
        # Off-peak hit $0.003 (0.02 * $0.15), miss $0.15, output $0.60; peak max $0.30/$1.20.
        return _ModelPricing(0.15, 0.60, 0.30, 1.20, cache_hit_factor=0.02)
    if "deepseek" in lower:
        return _PROVIDER_DEFAULT_PRICING["deepseek"]
    if "gpt-oss-20b" in lower:
        return _PROVIDER_DEFAULT_PRICING["groq"]
    return _PROVIDER_DEFAULT_PRICING[provider]


@lru_cache(maxsize=1)
def _has_tiktoken() -> bool:
    return importlib.util.find_spec("tiktoken") is not None


def _encode_tokens_with_tiktoken(text: str, model_id: str) -> int:
    import tiktoken  # type: ignore[import-not-found]

    try:
        enc = tiktoken.encoding_for_model(model_id)
    except KeyError:
        enc = tiktoken.get_encoding("cl100k_base")
    return len(enc.encode(text))


_CJK_TOKEN_RE = re.compile(r"[\u3000-\u9fff\uf900-\ufaff\uff00-\uffef]")


def count_tokens_estimate(
    text: str,
    model_id: str = "",
    *,
    use_tiktoken: bool | None = None,
) -> tuple[int, Literal["tiktoken", "heuristic"]]:
    """Count tokens using tiktoken if available, else the CJK-aware heuristic."""
    has_tt = _has_tiktoken() if use_tiktoken is None else use_tiktoken
    backend: Literal["tiktoken", "heuristic"] = "tiktoken" if has_tt else "heuristic"
    if not text:
        return 0, backend
    if has_tt:
        return _encode_tokens_with_tiktoken(text, model_id), backend
    cjk_count = len(_CJK_TOKEN_RE.findall(text))
    if cjk_count == 0:
        return max(1, math.ceil(len(text) / 3.8)), backend
    other_count = len(text) - cjk_count
    return max(1, math.ceil(cjk_count / 1.5 + other_count / 3.8)), backend


def estimate_translation_cost(
    units: Sequence[TranslationItem] | Sequence[str],
    *,
    provider: AIProviderKind,
    model_id: str,
    batch_size: int | None = None,
    system_prompt_tokens: int = 600,
    glossary_tokens_per_batch: int = 120,
    context_window_tokens: int = 180,
    mode: TranslationMode = "ai",
    billing_tier: BillingTier = "free",
    base_url: str | None = None,
    style_profile: GameStyleProfile | None = None,
    short_phrases: ShortPhraseDict | None = None,
    source_lang: str = "en",
    as_of: date | None = None,
    is_batch: bool = False,
) -> CostEstimate:
    """Estimate input/output tokens and min/max USD cost before executing AI translation."""
    normalized_items = [
        u
        if isinstance(u, TranslationItem)
        else TranslationItem(unit_id=f"u{idx}", source_text=str(u), bucket="DIALOGUE")
        for idx, u in enumerate(units)
    ]
    pricing = _lookup_pricing(provider, model_id, base_url=base_url, as_of=as_of)
    ds_off_peak = (not is_deepseek_peak()) if provider == "deepseek" else None
    has_tt = _has_tiktoken()
    backend: Literal["tiktoken", "heuristic"] = "tiktoken" if has_tt else "heuristic"

    skipped_units = 0
    ai_units = 0
    free_units = 0
    texts: list[str] = []

    if mode == "hybrid":
        from lokarpg.translators.ai_translator import classify_hybrid_route
        from lokarpg.translators.free_google import ShortPhraseDict as _ShortPhraseDict

        sp_dict = (
            short_phrases
            if short_phrases is not None
            else _ShortPhraseDict(source_lang=source_lang)
        )
        for item in normalized_items:
            if normalize_for_translation(
                item.source_text, bucket=item.bucket, source_lang=source_lang
            ).skip_translation:
                skipped_units += 1
                continue
            route = classify_hybrid_route(
                item,
                style_profile=style_profile,
                short_phrases=sp_dict,
                source_lang=source_lang,
            )
            if route == "free":
                free_units += 1
            else:
                ai_units += 1
                texts.append(item.source_text)
    elif mode == "free":
        for item in normalized_items:
            if normalize_for_translation(
                item.source_text, bucket=item.bucket, source_lang=source_lang
            ).skip_translation:
                skipped_units += 1
            else:
                free_units += 1
    else:
        for item in normalized_items:
            if normalize_for_translation(
                item.source_text, bucket=item.bucket, source_lang=source_lang
            ).skip_translation:
                skipped_units += 1
            else:
                ai_units += 1
                texts.append(item.source_text)

    est_cfg = AIProviderConfig(
        provider=provider,
        model_id=model_id,
        billing_tier=billing_tier,
        base_url=base_url if provider in ("ollama", "openai_compat") else None,
    )
    rpd_limit = resolved_rpd_limit(est_cfg)

    if not texts:
        return CostEstimate(
            provider=provider,
            model_id=model_id,
            input_tokens=0,
            estimated_output_tokens_min=0,
            estimated_output_tokens_max=0,
            min_usd=0.0,
            max_usd=0.0,
            pricing_table_date=PRICING_TABLE_DATE,
            tokenizer_backend=backend,
            mode=mode,
            ai_units=ai_units,
            free_units=free_units,
            skipped_units=skipped_units,
            estimated_requests=0,
            rpd_limit=rpd_limit,
        )

    default_batch_size = recommended_batch_sizing(est_cfg, source_lang=source_lang).max_batch_items
    eff_batch = max(1, batch_size if batch_size is not None else default_batch_size)
    num_batches = math.ceil(len(texts) / eff_batch)
    estimated_requests = 1 + num_batches

    source_tokens = 0
    for text in texts:
        toks, _ = count_tokens_estimate(text, model_id, use_tiktoken=has_tt)
        source_tokens += toks

    static_prefix_per_batch = max(0, system_prompt_tokens) + max(0, glossary_tokens_per_batch)
    dynamic_input_tokens = source_tokens + num_batches * max(0, context_window_tokens)
    total_input_tokens = dynamic_input_tokens + num_batches * static_prefix_per_batch

    # Prefix caching discounts the static system/profile prefix from batch 2 onward when eligible.
    cache_eligible = static_prefix_per_batch >= pricing.min_cache_tokens
    if cache_eligible and num_batches > 1:
        write_mult = 1.0 if is_batch else pricing.cache_write_factor
        discounted_prefix_tokens = (static_prefix_per_batch * write_mult) + (
            (num_batches - 1) * static_prefix_per_batch * pricing.cache_hit_factor
        )
        min_effective_input_tokens = dynamic_input_tokens + discounted_prefix_tokens
    else:
        min_effective_input_tokens = float(total_input_tokens)

    wrapper_overhead = 8 * len(texts)
    out_min = round(source_tokens * 1.25) + wrapper_overhead
    out_max = round(source_tokens * 1.40) + wrapper_overhead

    min_usd = (min_effective_input_tokens / 1_000_000.0) * pricing.in_min_per_1m + (
        out_min / 1_000_000.0
    ) * pricing.out_min_per_1m
    max_usd = (total_input_tokens / 1_000_000.0) * pricing.in_max_per_1m + (
        out_max / 1_000_000.0
    ) * pricing.out_max_per_1m
    is_openai_default = provider == "openai_compat" and _is_official_openai_base_url(base_url)
    if is_batch and (provider == "gemini" or is_openai_default):
        min_usd *= 0.5
        max_usd *= 0.5

    eff_date = as_of if as_of is not None else datetime.now(UTC).date()
    pricing_note = ""
    if provider == "gemini" and eff_date >= GEMINI_2027_RATE_HIKE_DATE:
        if any(tok in model_id.lower() for tok in ("gemini-3.6-flash", "gemini-3.8-flash")):
            pricing_note = "Tarif Gemini 3.6/3.8 Flash 2x berlaku mulai 1 Jan 2027."
        if pricing.cache_write_factor > 1.0 and not is_batch:
            suffix = "Surcharge cache-write 1.25x berlaku mulai 12 Jan 2027 (non-Batch)."
            pricing_note = f"{pricing_note} {suffix}".strip()

    return CostEstimate(
        provider=provider,
        model_id=model_id,
        input_tokens=total_input_tokens,
        estimated_output_tokens_min=out_min,
        estimated_output_tokens_max=out_max,
        min_usd=round(min_usd, 8),
        max_usd=round(max(min_usd, max_usd), 8),
        pricing_table_date=PRICING_TABLE_DATE,
        tokenizer_backend=backend,
        mode=mode,
        ai_units=ai_units,
        free_units=free_units,
        skipped_units=skipped_units,
        estimated_requests=estimated_requests,
        rpd_limit=rpd_limit,
        is_off_peak=ds_off_peak,
        pricing_note=pricing_note,
    )


def _convert_schema_value(val: Any) -> Any:
    if isinstance(val, dict):
        return _to_gemini_schema(val)
    if isinstance(val, list):
        return [_convert_schema_value(item) for item in val]
    return val


def _to_gemini_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Convert standard JSON Schema types to Gemini OpenAPI uppercase schema."""
    converted: dict[str, Any] = {}
    for key, val in schema.items():
        if key == "additionalProperties":
            continue
        if key == "type" and isinstance(val, str):
            converted[key] = val.upper()
        elif key == "properties" and isinstance(val, dict):
            converted[key] = {k: _to_gemini_schema(v) for k, v in val.items()}
        else:
            converted[key] = _convert_schema_value(val)
    return converted


_RETRY_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ms|s)\s*$", re.IGNORECASE)
_GO_DURATION_PART_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(ms|s|m|h)", re.IGNORECASE)
_MAX_PARSED_RETRY_DELAY = 120.0


def _clamp_positive_delay(val: float) -> float | None:
    if not math.isfinite(val) or val <= 0.0:
        return None
    return min(_MAX_PARSED_RETRY_DELAY, val)


def _parse_go_duration_seconds(raw: str) -> float | None:
    text = raw.strip()
    if not text:
        return None
    pos = 0
    total = 0.0
    matched = False
    for m in _GO_DURATION_PART_RE.finditer(text):
        if m.start() != pos:
            return None
        matched = True
        pos = m.end()
        num = float(m.group(1))
        unit = m.group(2).lower()
        if unit == "ms":
            total += num / 1000.0
        elif unit == "s":
            total += num
        elif unit == "m":
            total += num * 60.0
        elif unit == "h":
            total += num * 3600.0
    if not matched or pos != len(text):
        return None
    return _clamp_positive_delay(total)


def _parse_reset_timestamp_or_seconds(raw: str) -> float | None:
    text = raw.strip()
    if not text:
        return None
    dur = _parse_go_duration_seconds(text)
    if dur is not None:
        return dur
    try:
        num = float(text)
    except ValueError:
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return _clamp_positive_delay((dt - datetime.now(UTC)).total_seconds())
        except ValueError:
            return None
    if not math.isfinite(num):
        return None
    now_ts = datetime.now(UTC).timestamp()
    if num > 1e11:
        return _clamp_positive_delay((num / 1000.0) - now_ts)
    if num > 1e9:
        return _clamp_positive_delay(num - now_ts)
    return _clamp_positive_delay(num)


def _unwrap_error_payload(resp: httpx.Response) -> dict[str, Any] | None:
    try:
        raw = resp.json()
    except ValueError:
        return None
    if isinstance(raw, list) and raw:
        raw = raw[0]
    if not isinstance(raw, dict):
        return None
    err = raw.get("error")
    return err if isinstance(err, dict) else raw


def _parse_retry_delay_seconds(resp: httpx.Response) -> float | None:
    """Parse Gemini RetryInfo, Retry-After, and non-Gemini rate-limit reset headers."""
    err = _unwrap_error_payload(resp)
    if err is not None:
        details = err.get("details")
        if isinstance(details, list):
            for entry in details:
                if not isinstance(entry, dict):
                    continue
                type_tag = str(entry.get("@type", ""))
                if type_tag.endswith("RetryInfo") or "retryDelay" in entry:
                    raw_delay = entry.get("retryDelay")
                    if isinstance(raw_delay, str):
                        parsed = _parse_go_duration_seconds(raw_delay)
                        if parsed is not None:
                            return parsed

    retry_after = resp.headers.get("retry-after")
    if retry_after:
        raw_hdr = retry_after.strip()
        try:
            parsed_num = _clamp_positive_delay(float(raw_hdr))
            if parsed_num is not None:
                return parsed_num
        except ValueError:
            try:
                dt = email.utils.parsedate_to_datetime(raw_hdr)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
                parsed_dt = _clamp_positive_delay((dt - datetime.now(UTC)).total_seconds())
                if parsed_dt is not None:
                    return parsed_dt
            except (TypeError, ValueError, OverflowError):
                pass

    # Merge OpenRouter upstream error.metadata.headers when present.
    hdr_map: dict[str, str] = {k.lower(): v for k, v in resp.headers.items()}
    if isinstance(err, dict):
        meta = err.get("metadata")
        if isinstance(meta, dict) and isinstance(meta.get("headers"), dict):
            for mk, mv in meta["headers"].items():
                if isinstance(mk, str) and mv is not None:
                    hdr_map.setdefault(mk.lower(), str(mv))

    candidates: list[float] = []
    for key in (
        "x-ratelimit-reset-requests",
        "x-ratelimit-reset-tokens",
        "x-ratelimit-reset",
        "ratelimit-reset",
        "anthropic-ratelimit-requests-reset",
        "anthropic-ratelimit-tokens-reset",
    ):
        raw_val = hdr_map.get(key)
        if not raw_val:
            continue
        parsed_val = _parse_reset_timestamp_or_seconds(raw_val)
        if parsed_val is not None:
            candidates.append(parsed_val)
    if candidates:
        return max(candidates)
    return None


_QUOTA_LIMIT_ZERO_RE = re.compile(r"\blimit\s*(?::|=|is)\s*0\b", re.IGNORECASE)
_HARD_BILLING_CODE_TOKENS: tuple[str, ...] = (
    "insufficient_quota",
    "insufficient quota",
    "billing_not_active",
    "billing not active",
    "billing_hard_limit_reached",
    "billing hard limit",
    "billing account is disabled",
    "insufficient_balance",
    "insufficient balance",
    "credit balance",
    "credits exhausted",
    "insufficient credit",
    "out of credits",
    "no credits remaining",
)
_DAILY_QUOTA_TOKENS: tuple[str, ...] = ("perday", "per_day", "daily", "rpd")
_TRANSIENT_RATE_QUOTA_TOKENS: tuple[str, ...] = (
    "perminute",
    "per_minute",
    "requests_per_minute",
    "tokens_per_minute",
    "rpm",
    "tpm",
    "persecond",
    "per_second",
)


def _iter_quota_violations(err: dict[str, Any]) -> list[dict[str, Any]]:
    details = err.get("details")
    if not isinstance(details, list):
        return []
    violations_out: list[dict[str, Any]] = []
    for entry in details:
        if not isinstance(entry, dict):
            continue
        type_tag = str(entry.get("@type", ""))
        if not type_tag.endswith("QuotaFailure") and "violations" not in entry:
            continue
        violations = entry.get("violations")
        if not isinstance(violations, list):
            continue
        for v in violations:
            if isinstance(v, dict):
                violations_out.append(v)
    return violations_out


def _has_hard_billing_signal(err: dict[str, Any]) -> bool:
    code_type = " ".join(str(err.get(k, "")) for k in ("code", "type", "status")).lower()
    if any(
        tok in code_type
        for tok in ("insufficient_quota", "billing_", "credit", "balance", "payment_required")
    ):
        return True
    msg = str(err.get("message", "")).lower()
    if _QUOTA_LIMIT_ZERO_RE.search(msg):
        return True
    return any(tok in msg for tok in _HARD_BILLING_CODE_TOKENS)


def _is_transient_rpm_quota_failure(err: dict[str, Any]) -> bool:
    """Return True when every QuotaFailure violation is strictly per-minute/per-second."""
    violations = _iter_quota_violations(err)
    if not violations or _has_hard_billing_signal(err):
        return False
    for v in violations:
        raw_val = v.get("quotaValue")
        if raw_val is not None and str(raw_val).strip() == "0":
            return False
        joined = " ".join(
            str(v.get(k, "")) for k in ("quotaId", "quotaMetric", "description")
        ).lower()
        if _QUOTA_LIMIT_ZERO_RE.search(joined):
            return False
        if any(tok in joined for tok in _DAILY_QUOTA_TOKENS):
            return False
        if not any(tok in joined for tok in _TRANSIENT_RATE_QUOTA_TOKENS):
            return False
    return True


def _is_daily_quota_exhausted(resp: httpx.Response) -> bool:
    """Return True when HTTP 429 payload indicates daily (RPD / TPD / PerDay) quota exhaustion."""
    if resp.status_code != 429:
        return False
    err = _unwrap_error_payload(resp)
    if err is None:
        return False
    for v in _iter_quota_violations(err):
        joined = " ".join(
            str(v.get(k, "")) for k in ("quotaId", "quotaMetric", "description")
        ).lower()
        if any(tok in joined for tok in _DAILY_QUOTA_TOKENS):
            return True
    joined_err = _extract_error_text(err, resp.text)
    return any(
        tok in joined_err
        for tok in (
            "requests per day",
            "tokens per day",
            "perday",
            "per-day",
            "daily limit",
            "daily quota",
            "daily token",
            "per day quota",
            "(tpd)",
            "(rpd)",
            "free-models-per-day",
        )
    )


_PAYMENT_OR_QUOTA_TOKENS: tuple[str, ...] = (
    "insufficient_quota",
    "insufficient quota",
    "exceeded your current quota",
    "insufficient balance",
    "insufficient_balance",
    "insufficient credits",
    "insufficient credit",
    "no credits remaining",
    "out of credits",
    "credit balance is too low",
    "credits exhausted",
    "billing_not_active",
    "billing not active",
    "billing account is disabled",
    "billing_hard_limit_reached",
    "billing hard limit",
    "account is not active",
    "payment required",
    "payment_required",
)


def _is_payment_or_quota_exhausted(resp: httpx.Response) -> bool:
    """Return True when response indicates HTTP 402, billing/credit 400, or quota 429."""
    if resp.status_code == 402:
        return True
    if resp.status_code == 400:
        err_400 = _unwrap_error_payload(resp)
        joined_400 = _extract_error_text(err_400, resp.text)
        return any(tok in joined_400 for tok in _HARD_BILLING_CODE_TOKENS)
    if resp.status_code != 429:
        return False
    err = _unwrap_error_payload(resp)
    if err is not None and _is_transient_rpm_quota_failure(err):
        return False
    joined = _extract_error_text(err, resp.text)
    return any(tok in joined for tok in _PAYMENT_OR_QUOTA_TOKENS)


def build_token_bucket_pacer(
    config: AIProviderConfig,
    *,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> TokenBucketPacer:
    """Create a TokenBucketPacer configured from an AIProviderConfig."""
    eff_concurrency = config.resolved_concurrency()
    eff_rpm = config.resolved_rpm_limit()
    eff_burst: float | None = (
        float(eff_concurrency)
        if eff_rpm is not None
        and is_paid_tier_config(
            config.provider,
            config.model_id,
            billing_tier=config.billing_tier,
            base_url=config.base_url,
        )
        else None
    )
    return TokenBucketPacer(
        rpm=eff_rpm,
        tpm=config.resolved_tpm_limit(),
        rpm_burst=eff_burst,
        sleep_fn=sleep_fn,
        clock=clock,
    )


@dataclass
class _KeySlotState:
    index: int
    secret: SecretStr
    pacer: TokenBucketPacer
    circuit_breaker: CircuitBreaker
    disabled_reason: Literal["quota_rpd", "payment_required", "auth_error"] | None = None
    last_error: BaseException | None = None


class KeyPoolState:
    """Shared per-key rotation, pacer, and circuit-breaker state across pipeline stages."""

    def __init__(
        self,
        config: AIProviderConfig,
        *,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        rng: Callable[[], float] = random.random,
        on_event: Callable[[str], None] | None = None,
        round_robin: bool = False,
    ) -> None:
        keys = config.resolved_api_keys()
        self.slots: list[_KeySlotState] = [
            _KeySlotState(
                index=idx,
                secret=secret,
                pacer=build_token_bucket_pacer(config, sleep_fn=sleep_fn, clock=clock),
                circuit_breaker=CircuitBreaker(clock=clock, rng=rng),
            )
            for idx, secret in enumerate(keys)
        ]
        self.active_index: int = 0
        self._round_robin = bool(round_robin)
        self._lock = threading.Lock()
        self._on_event = on_event

    def _emit_event(self, message: str) -> None:
        if self._on_event is not None:
            try:
                self._on_event(message)
            except Exception:  # noqa: BLE001
                return

    def enabled_count(self) -> int:
        with self._lock:
            return sum(1 for slot in self.slots if slot.disabled_reason is None)

    def active_circuit_breaker(self) -> CircuitBreaker:
        with self._lock:
            if not self.slots:
                raise RuntimeError("KeyPoolState has no configured key slots")
            current = self.slots[self.active_index % len(self.slots)]
            if current.disabled_reason is None:
                return current.circuit_breaker
            for slot in self.slots:
                if slot.disabled_reason is None:
                    return slot.circuit_breaker
            return current.circuit_breaker

    def is_any_half_open(self) -> bool:
        with self._lock:
            return any(
                slot.disabled_reason is None and slot.circuit_breaker.state == "half_open"
                for slot in self.slots
            )

    def select_slot(self) -> _KeySlotState:
        with self._lock:
            enabled = [slot for slot in self.slots if slot.disabled_reason is None]
            if not enabled:
                for slot in reversed(self.slots):
                    if slot.last_error is not None:
                        raise slot.last_error
                raise DailyQuotaExhaustedError(
                    "Semua API key untuk provider ini telah habis atau tidak valid."
                )
            total = len(self.slots)
            half_open_busy: _KeySlotState | None = None
            for offset in range(total):
                cand = self.slots[(self.active_index + offset) % total]
                if cand.disabled_reason is not None:
                    continue
                state = cand.circuit_breaker.state
                if state == "open":
                    continue
                if state == "half_open" and cand.circuit_breaker.is_half_open_probe_in_flight():
                    if half_open_busy is None:
                        half_open_busy = cand
                    continue
                self.active_index = (cand.index + 1) % total if self._round_robin else cand.index
                return cand
            if half_open_busy is not None:
                self.active_index = half_open_busy.index
                return half_open_busy
            best = min(enabled, key=lambda s: s.circuit_breaker.remaining_cooldown_seconds())
            self.active_index = best.index
            return best

    def mark_disabled(
        self,
        slot: _KeySlotState,
        reason: Literal["quota_rpd", "payment_required", "auth_error"],
        err: BaseException,
    ) -> bool:
        """Disable `slot` permanently for this pool; return True if another key remains."""
        next_idx: int | None = None
        with self._lock:
            slot.disabled_reason = reason
            slot.last_error = err
            enabled = [s for s in self.slots if s.disabled_reason is None]
            if not enabled:
                return False
            total = len(self.slots)
            for offset in range(1, total + 1):
                cand = self.slots[(slot.index + offset) % total]
                if cand.disabled_reason is None:
                    self.active_index = cand.index
                    next_idx = cand.index
                    break
        if next_idx is not None:
            self._emit_event(
                f"Kunci API #{slot.index + 1} dinonaktifkan ({reason}); "
                f"beralih ke Kunci #{next_idx + 1}."
            )
        return True

    def rotate_after_rate_limit(self, slot: _KeySlotState) -> bool:
        """Rotate to another non-open enabled key after 429 RPM/TPM; return True if rotated."""
        next_idx: int | None = None
        with self._lock:
            total = len(self.slots)
            for offset in range(1, total):
                cand = self.slots[(slot.index + offset) % total]
                if cand.disabled_reason is None and cand.circuit_breaker.state != "open":
                    self.active_index = cand.index
                    next_idx = cand.index
                    break
        if next_idx is not None:
            self._emit_event(
                f"Kunci API #{slot.index + 1} terkena batas sementara; "
                f"beralih ke Kunci #{next_idx + 1}."
            )
            return True
        return False


class AIClient:
    """Unified httpx-based client for OpenAI-compatible, Gemini REST, and Ollama."""

    def __init__(
        self,
        config: AIProviderConfig,
        *,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        circuit_breaker: CircuitBreaker | None = None,
        rate_limiter: AsyncRateLimiter | None = None,
        pacer: TokenBucketPacer | None = None,
        key_pool: KeyPoolState | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        rng: Callable[[], float] = random.random,
        max_retries: int = 2,
        telemetry: BackendTelemetry | None = None,
        cancel_event: asyncio.Event | None = None,
        session_id: str | None = None,
    ) -> None:
        self.config = config
        self.session_id: str | None = session_id
        self._owns_client = client is None
        effective_transport = (
            transport
            if transport is not None
            else PinnedDNSTransport(http2=importlib.util.find_spec("h2") is not None)
        )
        read_timeout = config.resolved_timeout()
        effective_timeout = httpx.Timeout(
            connect=min(10.0, read_timeout),
            read=read_timeout,
            write=min(15.0, read_timeout),
            pool=min(10.0, read_timeout),
        )
        self._client = client or httpx.AsyncClient(
            transport=effective_transport,
            timeout=effective_timeout,
            follow_redirects=False,
        )
        self.telemetry = telemetry or BackendTelemetry()
        eff_concurrency = config.resolved_concurrency()
        resolved_keys = config.resolved_api_keys()
        if key_pool is not None and len(key_pool.slots) > 1:
            self._key_pool: KeyPoolState | None = key_pool
        elif len(resolved_keys) > 1:
            self._key_pool = KeyPoolState(config, sleep_fn=sleep_fn, clock=clock, rng=rng)
        else:
            self._key_pool = None

        if self._key_pool is not None:
            first_slot = self._key_pool.select_slot()
            self.circuit_breaker = circuit_breaker or first_slot.circuit_breaker
            self.pacer = pacer or first_slot.pacer
        else:
            self.circuit_breaker = circuit_breaker or CircuitBreaker(clock=clock, rng=rng)
            self.pacer = pacer or build_token_bucket_pacer(
                config,
                sleep_fn=sleep_fn,
                clock=clock,
            )
        self.rate_limiter = rate_limiter or AsyncRateLimiter(
            max_concurrency=eff_concurrency,
            min_delay=0.0,
            max_delay=0.0,
            sleep_fn=sleep_fn,
            clock=clock,
            rng=rng,
            on_wait=self._record_pacer_wait,
            cancel_event=cancel_event,
        )
        self.telemetry.current_rpm = self.pacer.rpm
        self._sleep_fn = sleep_fn
        self._clock = clock
        self._rng = rng
        self._cancel_event = cancel_event
        self.max_retries = max(0, max_retries)
        self._thinking_param_unsupported: set[tuple[str, str]] = set()

    def _record_pacer_wait(self, seconds: float) -> None:
        self.telemetry.pacer_wait_seconds += seconds

    def _thinking_model_key(self) -> tuple[str, str]:
        return (self.config.provider, self.config.model_id.strip().lower())

    @property
    def active_circuit_breaker(self) -> CircuitBreaker:
        """Return the circuit breaker for the active enabled pool slot, else single breaker."""
        if self._key_pool is not None:
            return self._key_pool.active_circuit_breaker()
        return self.circuit_breaker

    def is_any_half_open(self) -> bool:
        """Return True when any enabled key slot (or single breaker) is probing half_open."""
        if self._key_pool is not None:
            return self._key_pool.is_any_half_open()
        return self.circuit_breaker.state == "half_open"

    def is_circuit_open(self) -> bool:
        """Return True when all enabled key slots (or single circuit breaker) are open."""
        if self._key_pool is not None:
            with self._key_pool._lock:
                enabled = [slot for slot in self._key_pool.slots if slot.disabled_reason is None]
                if not enabled:
                    return True
                return all(slot.circuit_breaker.state == "open" for slot in enabled)
        return self.circuit_breaker.state == "open"

    def remaining_cooldown_seconds(self) -> float:
        """Return remaining circuit-breaker cooldown seconds, or 0.0 when not open."""
        if self._key_pool is not None:
            with self._key_pool._lock:
                enabled = [slot for slot in self._key_pool.slots if slot.disabled_reason is None]
                if not enabled or any(slot.circuit_breaker.state != "open" for slot in enabled):
                    return 0.0
                return min(slot.circuit_breaker.remaining_cooldown_seconds() for slot in enabled)
        return self.circuit_breaker.remaining_cooldown_seconds()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the owned AsyncClient."""
        if self._owns_client:
            await self._client.aclose()

    def _secret_value(self) -> str | None:
        keys = self.config.resolved_api_keys()
        return keys[0].get_secret_value() if keys else None

    def _all_secret_values(self, active_secret: str | None = "") -> tuple[str, ...]:
        out: list[str] = []
        seen: set[str] = set()
        candidates: list[str] = []
        if active_secret:
            candidates.append(active_secret)
        if self._key_pool is not None:
            candidates.extend(slot.secret.get_secret_value() for slot in self._key_pool.slots)
        candidates.extend(k.get_secret_value() for k in self.config.resolved_api_keys())
        for cand in candidates:
            if cand and cand not in seen:
                seen.add(cand)
                out.append(cand)
        return tuple(out)

    def _apply_auth_headers(self, headers: dict[str, str], secret: str | None) -> dict[str, str]:
        updated = dict(headers)
        updated.pop("x-goog-api-key", None)
        updated.pop("Authorization", None)
        if not secret:
            return updated
        if self.config.provider == "gemini":
            updated["x-goog-api-key"] = secret
        elif self.config.provider != "ollama":
            updated["Authorization"] = f"Bearer {secret}"
        return updated

    def _build_request(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        stage: AIStage,
        json_schema: dict[str, Any] | None,
        schema_name: str,
        temperature_override: float | None = None,
        max_tokens: int | None = None,
        session_id: str | None = None,
        repeat_penalty_override: float | None = None,
        skip_json_format: bool = False,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        base_url = self.config.resolved_base_url()
        headers: dict[str, str] = {"Content-Type": "application/json"}
        secret = self._secret_value()
        key = self._thinking_model_key()
        with _MODULE_THINKING_PARAM_LOCK:
            in_module_cache = key in _MODULE_THINKING_PARAM_UNSUPPORTED
        allow_thinking_param = (key not in self._thinking_param_unsupported) and (
            not in_module_cache
        )
        suppression = (
            resolve_thinking_suppression(self.config.provider, self.config.model_id)
            if allow_thinking_param
            else None
        )
        effective_temp = (
            self.config.temperature if temperature_override is None else temperature_override
        )
        eff_max_tokens = max(1, int(max_tokens)) if max_tokens is not None else None

        if self.config.provider == "gemini":
            if secret:
                headers["x-goog-api-key"] = secret
            safe_model_id = _validate_gemini_model_id(self.config.model_id)
            url = f"{base_url}/models/{safe_model_id}:generateContent"
            gen_cfg: dict[str, Any] = {}
            if not is_gemini_3_or_4(self.config.model_id):
                gen_cfg["temperature"] = effective_temp
            if eff_max_tokens is not None:
                gen_cfg["maxOutputTokens"] = eff_max_tokens
            if suppression is not None and suppression[0] == "generationConfig.thinkingConfig":
                gen_cfg["thinkingConfig"] = suppression[1]
            if json_schema is not None:
                gen_cfg["responseMimeType"] = "application/json"
                gen_cfg["responseSchema"] = _to_gemini_schema(json_schema)
            body: dict[str, Any] = {
                "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            }
            if gen_cfg:
                body["generationConfig"] = gen_cfg
            if system_prompt:
                body["systemInstruction"] = {"parts": [{"text": system_prompt}]}
            return url, headers, body

        if self.config.provider == "ollama":
            url = f"{base_url}/api/chat"
            num_ctx = 16384 if stage == "profiler" else 4096
            messages: list[dict[str, str]] = []
            if system_prompt:
                messages.append({"role": "system", "content": system_prompt})
            messages.append({"role": "user", "content": user_prompt})
            eff_repeat_penalty = (
                1.02 if repeat_penalty_override is None else float(repeat_penalty_override)
            )
            options: dict[str, Any] = {
                "num_ctx": num_ctx,
                "temperature": effective_temp,
                "repeat_penalty": eff_repeat_penalty,
            }
            if eff_max_tokens is not None:
                options["num_predict"] = eff_max_tokens
            body = {
                "model": self.config.model_id,
                "messages": messages,
                "stream": False,
                "keep_alive": "10m",
                "options": options,
            }
            if suppression is not None and suppression[0] == "think":
                body["think"] = suppression[1]
            if (
                json_schema is not None
                and not skip_json_format
                and not is_translategemma(self.config.model_id)
            ):
                body["format"] = json_schema
            return url, headers, body

        # OpenAI-compatible Chat Completions (DeepSeek, Groq, OpenRouter, Mistral, OpenAI-compat).
        if secret:
            headers["Authorization"] = f"Bearer {secret}"
        if self.config.provider == "openrouter":
            headers["HTTP-Referer"] = "https://github.com/isyanpcr/LokaRPG"
            headers["X-Title"] = "LokaRPG"
        url = resolve_openai_compat_chat_url(base_url)
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": user_prompt})
        body = {
            "model": self.config.model_id,
            "messages": messages,
        }
        uses_oai_reasoning = self.config.provider == "openai_compat" and is_openai_reasoning_model(
            self.config.model_id
        )
        is_official_oai = _is_official_openai_base_url(base_url)
        omit_temp = (
            is_gemini_3_or_4(self.config.model_id)
            or uses_oai_reasoning
            or (
                self.config.provider == "openai_compat"
                and is_official_oai
                and is_gpt6_luna_model(self.config.model_id)
            )
        )
        if not omit_temp:
            body["temperature"] = effective_temp
        if eff_max_tokens is not None:
            if uses_oai_reasoning:
                body["max_completion_tokens"] = eff_max_tokens
            else:
                body["max_tokens"] = eff_max_tokens
        if suppression is not None:
            param_key, param_val = suppression
            body[param_key] = param_val
        if json_schema is not None:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": schema_name,
                    "strict": True,
                    "schema": json_schema,
                },
            }
            if self.config.provider == "openrouter" and self.config.output_format == "json_schema":
                body["provider"] = {"require_parameters": True}
        eff_session_id = (session_id if session_id is not None else self.session_id) or ""
        if self.config.provider == "openrouter" and eff_session_id.strip():
            body["session_id"] = eff_session_id.strip()
        body = merge_extra_params(
            body,
            self.config.extra_params,
            has_json_schema=json_schema is not None,
        )
        return url, headers, body

    def _parse_response(self, data: Any) -> AIChatResult:
        if not isinstance(data, dict):
            return AIChatResult(
                text="",
                refused=True,
                refusal_reason="malformed_response",
                refusal_detail="Non-object JSON payload",
            )

        if self.config.provider == "gemini":
            in_toks, out_toks = _extract_gemini_usage_tokens(data)
            prompt_fb = data.get("promptFeedback")
            if isinstance(prompt_fb, dict) and prompt_fb.get("blockReason"):
                return AIChatResult(
                    text="",
                    input_tokens=in_toks,
                    output_tokens=out_toks,
                    refused=True,
                    refusal_reason="gemini_prompt_blocked",
                    refusal_detail=str(prompt_fb.get("blockReason")),
                )
            candidates = data.get("candidates")
            if not isinstance(candidates, list) or not candidates:
                return AIChatResult(
                    text="",
                    input_tokens=in_toks,
                    output_tokens=out_toks,
                    refused=True,
                    refusal_reason="gemini_empty_candidates",
                    refusal_detail="No candidates returned",
                )
            cand = candidates[0] if isinstance(candidates[0], dict) else {}
            finish_reason = str(cand.get("finishReason", ""))
            if finish_reason in _GEMINI_BLOCK_FINISH_REASONS:
                return AIChatResult(
                    text="",
                    input_tokens=in_toks,
                    output_tokens=out_toks,
                    refused=True,
                    refusal_reason="gemini_finish_blocked",
                    refusal_detail=finish_reason,
                )
            content = cand.get("content") if isinstance(cand.get("content"), dict) else {}
            parts = content.get("parts") if isinstance(content.get("parts"), list) else []
            text_chunks = [
                str(p["text"])
                for p in parts
                if isinstance(p, dict) and not p.get("thought") and isinstance(p.get("text"), str)
            ]
            joined = "".join(text_chunks).strip()
            return self._finalize_parsed_text(
                joined, in_toks, out_toks, truncated=(finish_reason == "MAX_TOKENS")
            )

        if self.config.provider == "ollama":
            msg = data.get("message") if isinstance(data.get("message"), dict) else {}
            raw_content = msg.get("content")
            text = _extract_message_content_text(raw_content)
            in_toks = _safe_token_int(data.get("prompt_eval_count"))
            out_toks = _safe_token_int(data.get("eval_count"))
            is_truncated = str(data.get("done_reason", "")) == "length"
            return self._finalize_parsed_text(text, in_toks, out_toks, truncated=is_truncated)

        # OpenAI-compatible (plus Anthropic stop_reason proxy normalization).
        in_toks, out_toks = _extract_openai_usage_tokens(data)
        if data.get("stop_reason") == "refusal":
            return AIChatResult(
                text="",
                input_tokens=in_toks,
                output_tokens=out_toks,
                refused=True,
                refusal_reason="anthropic_refusal",
                refusal_detail="stop_reason=refusal",
            )
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            return AIChatResult(
                text="",
                input_tokens=in_toks,
                output_tokens=out_toks,
                refused=True,
                refusal_reason="empty_choices",
                refusal_detail="No choices returned",
            )
        choice = choices[0] if isinstance(choices[0], dict) else {}
        finish_reason = choice.get("finish_reason")
        if finish_reason == "content_filter":
            return AIChatResult(
                text="",
                input_tokens=in_toks,
                output_tokens=out_toks,
                refused=True,
                refusal_reason="openai_content_filter",
                refusal_detail="finish_reason=content_filter",
            )
        if choice.get("stop_reason") == "refusal":
            return AIChatResult(
                text="",
                input_tokens=in_toks,
                output_tokens=out_toks,
                refused=True,
                refusal_reason="anthropic_refusal",
                refusal_detail="stop_reason=refusal",
            )
        message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
        refusal_field = message.get("refusal")
        if isinstance(refusal_field, str) and refusal_field.strip():
            return AIChatResult(
                text="",
                input_tokens=in_toks,
                output_tokens=out_toks,
                refused=True,
                refusal_reason="openai_message_refusal",
                refusal_detail=refusal_field.strip(),
            )
        raw_content = message.get("content")
        text = _extract_message_content_text(raw_content)
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        in_toks = _safe_token_int(usage.get("prompt_tokens"))
        out_toks = _safe_token_int(usage.get("completion_tokens"))
        is_truncated = (
            finish_reason == "length"
            or data.get("stop_reason") == "max_tokens"
            or choice.get("stop_reason") == "max_tokens"
        )
        return self._finalize_parsed_text(text, in_toks, out_toks, truncated=is_truncated)

    def _finalize_parsed_text(
        self,
        text: str,
        in_toks: int,
        out_toks: int,
        *,
        truncated: bool = False,
    ) -> AIChatResult:
        if not text.strip():
            if truncated:
                return AIChatResult(
                    text="",
                    refused=False,
                    truncated=True,
                    input_tokens=in_toks,
                    output_tokens=out_toks,
                )
            return AIChatResult(
                text="",
                refused=True,
                refusal_reason="empty_response",
                refusal_detail="Empty model output",
                input_tokens=in_toks,
                output_tokens=out_toks,
            )
        soft_reason = detect_textual_refusal(text)
        if soft_reason is not None:
            return AIChatResult(
                text="",
                refused=True,
                refusal_reason=soft_reason,
                refusal_detail=text[:200],
                input_tokens=in_toks,
                output_tokens=out_toks,
            )
        return AIChatResult(
            text=text,
            refused=False,
            truncated=truncated,
            input_tokens=in_toks,
            output_tokens=out_toks,
        )

    async def complete(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        stage: AIStage,
        json_schema: dict[str, Any] | None = None,
        schema_name: str = "translation_batch",
        temperature_override: float | None = None,
        max_retries_override: int | None = None,
        max_tokens: int | None = None,
        timeout_override: float | None = None,
        session_id: str | None = None,
        repeat_penalty_override: float | None = None,
        skip_json_format: bool = False,
    ) -> AIChatResult:
        """Execute one chat completion request with circuit breaking and secret redaction."""
        if (
            self.config.provider == "ollama"
            and is_translategemma(self.config.model_id)
            and stage == "profiler"
        ):
            raise UnsupportedModelStageError(
                "translategemma cannot run Stage 1 Auto-Profiler; use it only in Stage 2"
            )

        est_in_tokens, _ = count_tokens_estimate(
            f"{system_prompt}\n{user_prompt}",
            self.config.model_id,
        )
        user_tokens, _ = count_tokens_estimate(user_prompt, self.config.model_id)
        effective_max_tokens = max_tokens
        if (
            effective_max_tokens is None
            and stage != "profiler"
            and (json_schema is not None or user_tokens >= 32)
        ):
            supp = resolve_thinking_suppression(self.config.provider, self.config.model_id)
            has_residual_thinking = (
                (
                    supp is not None
                    and supp[0] == "generationConfig.thinkingConfig"
                    and isinstance(supp[1], dict)
                    and supp[1].get("thinkingLevel") == "minimal"
                )
                or (
                    supp is not None
                    and supp[0] == "reasoning_effort"
                    and supp[1] not in ("none", False)
                )
                or is_reasoning_model(self.config.provider, self.config.model_id)
            )
            if has_residual_thinking:
                effective_max_tokens = min(16384, max(2048, int(user_tokens * 3.0) + 1024))
            else:
                effective_max_tokens = min(8192, max(1024, int(user_tokens * 2.5) + 512))
            tpm_cap = self.config.resolved_tpm_limit()
            if self.config.provider == "groq" and tpm_cap is not None and tpm_cap <= 8_000:
                safe_tpm_out = max(512, int(tpm_cap * 0.90) - est_in_tokens)
                effective_max_tokens = min(effective_max_tokens, safe_tpm_out)
        url, headers, body = self._build_request(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            stage=stage,
            json_schema=json_schema,
            schema_name=schema_name,
            temperature_override=temperature_override,
            max_tokens=effective_max_tokens,
            session_id=session_id,
            repeat_penalty_override=repeat_penalty_override,
            skip_json_format=skip_json_format,
        )
        secret = self._secret_value()
        if stage == "repair" and effective_max_tokens is not None:
            est_out_tokens = min(
                max(1, int(effective_max_tokens)), max(64, int(user_tokens * 1.25))
            )
        else:
            est_out_tokens = (
                int(user_tokens * 1.25) if stage == "translator" else int(user_tokens * 0.5)
            )
        est_tokens = est_in_tokens + est_out_tokens
        eff_max_retries = (
            self.max_retries if max_retries_override is None else max(0, max_retries_override)
        )
        attempt = 0
        thinking_retried = False
        skip_pacer_for: TokenBucketPacer | None = None
        fast_rotations = 0

        async def _sleep_with_cancel(delay: float) -> None:
            if self._cancel_event is None:
                await self._sleep_fn(delay)
                return
            if self._cancel_event.is_set():
                raise asyncio.CancelledError("AI retry cancelled")

            async def _run_sleep() -> None:
                await self._sleep_fn(delay)

            sleep_task = asyncio.create_task(_run_sleep())
            cancel_task = asyncio.create_task(self._cancel_event.wait())
            try:
                done, pending = await asyncio.wait(
                    {sleep_task, cancel_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                if self._cancel_event.is_set() or cancel_task in done:
                    raise asyncio.CancelledError("AI retry cancelled")
                if sleep_task in done:
                    sleep_task.result()
            except BaseException:
                for task in (sleep_task, cancel_task):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(sleep_task, cancel_task, return_exceptions=True)
                raise

        async def _backoff_and_sleep(
            status_code: int,
            parsed_delay: float | None,
            rpm_after: float | None,
            cur_attempt: int,
        ) -> None:
            delay = (
                parsed_delay
                if parsed_delay is not None
                else min(8.0, 1.0 * (2**cur_attempt)) + 0.25 * self._rng()
            )
            self.telemetry.retry_count += 1
            self.telemetry.retry_backoff_seconds += delay
            if self.telemetry.on_rate_limit is not None:
                self.telemetry.on_rate_limit(status_code, delay, rpm_after)
            await _sleep_with_cancel(delay)

        active_probe_breaker: CircuitBreaker | None = None
        try:
            while attempt <= eff_max_retries:
                if self._cancel_event is not None and self._cancel_event.is_set():
                    raise asyncio.CancelledError("AI request cancelled")
                slot = self._key_pool.select_slot() if self._key_pool is not None else None
                active_breaker = slot.circuit_breaker if slot is not None else self.circuit_breaker
                active_pacer = slot.pacer if slot is not None else self.pacer
                active_secret = slot.secret.get_secret_value() if slot is not None else secret
                req_headers = (
                    self._apply_auth_headers(headers, active_secret)
                    if slot is not None
                    else headers
                )

                if active_breaker is not active_probe_breaker:
                    if active_probe_breaker is not None:
                        active_probe_breaker.release_half_open_probe()
                        active_probe_breaker = None
                    if active_breaker.try_enter():
                        active_probe_breaker = active_breaker
                elif active_breaker.state == "open":
                    active_breaker.ensure_closed()

                if skip_pacer_for is active_pacer:
                    skip_pacer_for = None
                    active_pacer.reconcile_tokens(est_tokens)
                else:
                    skip_pacer_for = None
                    if self._cancel_event is not None and isinstance(
                        active_pacer, TokenBucketPacer
                    ):
                        pacer_wait = await active_pacer.acquire(
                            est_tokens, cancel_event=self._cancel_event
                        )
                    else:
                        pacer_wait = await active_pacer.acquire(est_tokens)
                    self.telemetry.pacer_wait_seconds += pacer_wait
                transport_exc: httpx.TransportError | None = None
                resp: httpx.Response | None = None
                async with self.rate_limiter:
                    self.telemetry.requests_count += 1
                    net_start = self._clock()
                    try:
                        req_kwargs: dict[str, Any] = {
                            "headers": req_headers,
                            "json": body,
                        }
                        if timeout_override is not None:
                            req_kwargs["timeout"] = timeout_override
                        resp = await _read_capped_response(
                            self._client,
                            "POST",
                            url,
                            max_bytes=_MAX_AI_RESPONSE_BYTES,
                            **req_kwargs,
                        )
                    except TranslationBackendError:
                        active_pacer.reconcile_tokens(-est_tokens)
                        raise
                    except httpx.ConnectTimeout as exc:
                        if self.config.provider == "ollama":
                            active_pacer.reconcile_tokens(-est_tokens)
                            base = sanitize_error_text(
                                self.config.resolved_base_url(),
                                active_secret,
                                extra_secrets=self._all_secret_values(active_secret),
                            )
                            raise TranslationBackendError(
                                f"Ollama tidak merespons (timeout) di {base}. Pastikan aplikasi "
                                "Ollama berjalan atau pilih model lebih ringan; jika belum "
                                "terpasang, unduh di https://ollama.com/download.",
                                status_code=None,
                                retryable=False,
                                fail_fast=True,
                            ) from None
                        if is_local_openai_compat(self.config.provider, self.config.base_url):
                            active_pacer.reconcile_tokens(-est_tokens)
                            base = sanitize_error_text(
                                self.config.resolved_base_url(),
                                active_secret,
                                extra_secrets=self._all_secret_values(active_secret),
                            )
                            raise TranslationBackendError(
                                "Server OpenAI-compatible lokal tidak merespons (timeout) "
                                f"di {base}. Pastikan server lokal berjalan dan dapat dijangkau.",
                                status_code=None,
                                retryable=False,
                                fail_fast=True,
                            ) from None
                        transport_exc = exc
                    except httpx.TimeoutException as exc:
                        transport_exc = exc
                    except httpx.TransportError as exc:
                        if self.config.provider == "ollama":
                            active_pacer.reconcile_tokens(-est_tokens)
                            base = sanitize_error_text(
                                self.config.resolved_base_url(),
                                active_secret,
                                extra_secrets=self._all_secret_values(active_secret),
                            )
                            raise TranslationBackendError(
                                f"Ollama belum terpasang atau belum berjalan di {base}. Buka "
                                "aplikasi Ollama atau unduh di https://ollama.com/download.",
                                status_code=None,
                                retryable=False,
                                fail_fast=True,
                            ) from None
                        if isinstance(exc, httpx.ConnectError) and is_local_openai_compat(
                            self.config.provider, self.config.base_url
                        ):
                            active_pacer.reconcile_tokens(-est_tokens)
                            base = sanitize_error_text(
                                self.config.resolved_base_url(),
                                active_secret,
                                extra_secrets=self._all_secret_values(active_secret),
                            )
                            raise TranslationBackendError(
                                f"Server OpenAI-compatible lokal tidak dapat dijangkau di {base}. "
                                "Pastikan server lokal berjalan sebelum memulai terjemahan.",
                                status_code=None,
                                retryable=False,
                                fail_fast=True,
                            ) from None
                        transport_exc = exc
                    except httpx.HTTPError as exc:
                        if self.config.provider == "ollama":
                            base = sanitize_error_text(
                                self.config.resolved_base_url(),
                                active_secret,
                                extra_secrets=self._all_secret_values(active_secret),
                            )
                            raise TranslationBackendError(
                                f"Ollama belum terpasang atau belum berjalan di {base}. Buka "
                                "aplikasi Ollama atau unduh di https://ollama.com/download.",
                                status_code=None,
                                retryable=False,
                                fail_fast=True,
                            ) from None
                        active_pacer.reconcile_tokens(-est_tokens)
                        msg = sanitize_error_text(
                            str(exc),
                            active_secret,
                            extra_secrets=self._all_secret_values(active_secret),
                        )
                        raise TranslationBackendError(f"AI transport error: {msg}") from None
                    finally:
                        self.telemetry.api_network_seconds += max(0.0, self._clock() - net_start)

                if transport_exc is not None:
                    active_pacer.reconcile_tokens(-est_tokens)
                    if attempt < eff_max_retries:
                        await _backoff_and_sleep(0, None, None, attempt)
                        skip_pacer_for = active_pacer
                        attempt += 1
                        continue
                    active_breaker.record_failure()
                    msg = sanitize_error_text(
                        str(transport_exc),
                        active_secret,
                        extra_secrets=self._all_secret_values(active_secret),
                    )
                    is_read_timeout = isinstance(
                        transport_exc, httpx.TimeoutException
                    ) and not isinstance(transport_exc, httpx.ConnectTimeout)
                    if self.config.provider == "ollama" and isinstance(
                        transport_exc, httpx.TimeoutException
                    ):
                        base = sanitize_error_text(
                            self.config.resolved_base_url(),
                            active_secret,
                            extra_secrets=self._all_secret_values(active_secret),
                        )
                        raise TranslationBackendError(
                            f"Ollama tidak merespons (timeout) di {base}. Pastikan aplikasi "
                            "Ollama berjalan atau pilih model lebih ringan; jika belum "
                            "terpasang, unduh di https://ollama.com/download.",
                            status_code=None,
                            retryable=True,
                            fail_fast=False,
                            is_timeout=is_read_timeout,
                        ) from None
                    raise TranslationBackendError(
                        f"AI transport error: {msg}",
                        status_code=None,
                        retryable=True,
                        is_timeout=is_read_timeout,
                    ) from None

                assert resp is not None
                if resp.status_code == 200:
                    try:
                        maybe_payload = resp.json()
                    except ValueError:
                        maybe_payload = None
                    if (
                        isinstance(maybe_payload, dict)
                        and isinstance(maybe_payload.get("error"), dict)
                        and not maybe_payload.get("choices")
                        and not maybe_payload.get("candidates")
                        and not maybe_payload.get("message")
                    ):
                        raw_code = maybe_payload["error"].get("code")
                        synth_code = (
                            raw_code
                            if isinstance(raw_code, int) and 400 <= raw_code <= 599
                            else 502
                        )
                        resp = httpx.Response(
                            synth_code,
                            json=maybe_payload,
                            headers=resp.headers,
                        )

                if (
                    not thinking_retried
                    and resp.status_code in (400, 422)
                    and _is_thinking_param_error(resp, self.config.provider)
                    and _strip_thinking_param(body, self.config.provider)
                ):
                    # Remember unsupported thinking params per (provider, model) across session &
                    # instances, except dynamic routers like openrouter/free.
                    active_pacer.reconcile_tokens(-est_tokens)
                    thinking_retried = True
                    unsupported_key = self._thinking_model_key()
                    if unsupported_key != ("openrouter", "openrouter/free"):
                        self._thinking_param_unsupported.add(unsupported_key)
                        with _MODULE_THINKING_PARAM_LOCK:
                            if (
                                len(_MODULE_THINKING_PARAM_UNSUPPORTED)
                                < _MAX_THINKING_CACHE_ENTRIES
                            ):
                                _MODULE_THINKING_PARAM_UNSUPPORTED.add(unsupported_key)
                    continue

                if _is_daily_quota_exhausted(resp):
                    active_pacer.reconcile_tokens(-est_tokens)
                    rpd_err = DailyQuotaExhaustedError(
                        (
                            "Kuota harian AI (RPD) habis. Progres tersimpan di cache "
                            "dan bisa dilanjutkan lagi nanti."
                        ),
                        status_code=resp.status_code,
                    )
                    if (
                        self._key_pool is not None
                        and slot is not None
                        and self._key_pool.mark_disabled(slot, "quota_rpd", rpd_err)
                    ):
                        skip_pacer_for = None
                        continue
                    raise rpd_err

                if _is_payment_or_quota_exhausted(resp):
                    active_pacer.reconcile_tokens(-est_tokens)
                    msg = (
                        f"Kredit atau kuota berbayar AI habis / memerlukan pembayaran "
                        f"(HTTP {resp.status_code}). Progres tersimpan di cache dan bisa "
                        "dilanjutkan dengan Mode Gratis atau provider lain."
                    )
                    pay_err = PaymentRequiredError(msg, status_code=resp.status_code)
                    if (
                        self._key_pool is not None
                        and slot is not None
                        and self._key_pool.mark_disabled(slot, "payment_required", pay_err)
                    ):
                        skip_pacer_for = None
                        continue
                    raise pay_err

                if resp.status_code in _RATE_LIMIT_STATUSES:
                    self.telemetry.rate_limit_429_count += 1
                    active_pacer.reconcile_tokens(-est_tokens)
                    active_pacer.throttle_on_rate_limit()
                    self.telemetry.current_rpm = active_pacer.rpm
                    if (
                        self._key_pool is not None
                        and slot is not None
                        and fast_rotations < max(0, self._key_pool.enabled_count() - 1)
                        and self._key_pool.rotate_after_rate_limit(slot)
                    ):
                        fast_rotations += 1
                        skip_pacer_for = None
                        continue
                    if attempt < eff_max_retries:
                        await _backoff_and_sleep(
                            resp.status_code,
                            _parse_retry_delay_seconds(resp),
                            active_pacer.rpm,
                            attempt,
                        )
                        attempt += 1
                        skip_pacer_for = active_pacer
                        continue
                    active_breaker.record_failure()
                    raise TranslationBackendError(
                        f"AI provider rate limited (HTTP {resp.status_code})",
                        status_code=resp.status_code,
                        retryable=True,
                    )

                if resp.status_code in _TRANSIENT_SERVER_STATUSES:
                    active_pacer.reconcile_tokens(-est_tokens)
                    if attempt < eff_max_retries:
                        await _backoff_and_sleep(
                            resp.status_code,
                            _parse_retry_delay_seconds(resp),
                            None,
                            attempt,
                        )
                        attempt += 1
                        skip_pacer_for = active_pacer
                        continue
                    active_breaker.record_failure()
                    raise TranslationBackendError(
                        f"AI provider temporarily unavailable (HTTP {resp.status_code})",
                        status_code=resp.status_code,
                        retryable=True,
                    )

                if self.config.provider == "ollama" and resp.status_code == 404:
                    active_pacer.reconcile_tokens(-est_tokens)
                    err_payload = _unwrap_error_payload(resp)
                    err_parts = [resp.text]
                    if isinstance(err_payload, dict):
                        for key in ("error", "message", "detail"):
                            val = err_payload.get(key)
                            if isinstance(val, str) and val:
                                err_parts.append(val)
                    if "not found" in " ".join(err_parts).lower():
                        raise TranslationBackendError(
                            f"Model '{self.config.model_id}' belum diunduh di Ollama lokal. "
                            f"Jalankan perintah: ollama pull {self.config.model_id}",
                            status_code=404,
                            retryable=False,
                            fail_fast=True,
                        )
                    raise TranslationBackendError(
                        f"AI provider HTTP {resp.status_code}: model or endpoint not found",
                        status_code=resp.status_code,
                        retryable=False,
                        fail_fast=True,
                    )

                if resp.status_code >= 500 or resp.status_code != 200:
                    active_pacer.reconcile_tokens(-est_tokens)
                    err_payload = _unwrap_error_payload(resp)
                    if _is_moderation_403(resp.status_code, resp.text, err_payload):
                        detail = ""
                        if isinstance(err_payload, dict) and err_payload.get("message"):
                            detail = sanitize_error_text(
                                str(err_payload["message"])[:200],
                                active_secret,
                                extra_secrets=self._all_secret_values(active_secret),
                            )
                        return AIChatResult(
                            text="",
                            refused=True,
                            refusal_reason="provider_moderation_403",
                            refusal_detail=detail or "HTTP 403 content moderation",
                        )
                    is_auth_err = _is_auth_key_error(resp.status_code, resp.text, err_payload)
                    is_ctx_overflow = _is_context_length_error(
                        resp.status_code, resp.text, err_payload
                    )
                    is_model_fatal = not is_ctx_overflow and _is_fatal_model_not_found_error(
                        resp.status_code,
                        resp.text,
                        err_payload,
                        has_json_schema=(json_schema is not None),
                    )
                    reason = (
                        "authentication error"
                        if is_auth_err
                        else (
                            "model not found or decommissioned"
                            if is_model_fatal
                            else (
                                "context length exceeded"
                                if is_ctx_overflow
                                else (
                                    "server error"
                                    if resp.status_code >= 500
                                    else "request rejected"
                                )
                            )
                        )
                    )
                    http_err = TranslationBackendError(
                        f"AI provider HTTP {resp.status_code}: {reason}",
                        status_code=resp.status_code,
                        retryable=resp.status_code >= 500,
                        # Keep 401 pauseable for Web resume; ai_translator already re-raises 401.
                        fail_fast=(is_auth_err and resp.status_code != 401) or is_model_fatal,
                        context_overflow=is_ctx_overflow,
                    )
                    if (
                        is_auth_err
                        and self._key_pool is not None
                        and slot is not None
                        and self._key_pool.mark_disabled(slot, "auth_error", http_err)
                    ):
                        skip_pacer_for = None
                        continue
                    raise http_err

                try:
                    payload = resp.json()
                except ValueError as exc:
                    active_pacer.reconcile_tokens(-est_tokens)
                    raise TranslationBackendError(
                        "AI provider returned non-JSON HTTP body"
                    ) from exc

                active_breaker.record_success()
                result = self._parse_response(payload)
                if result.input_tokens > 0:
                    self.telemetry.input_tokens += result.input_tokens
                if result.output_tokens > 0:
                    self.telemetry.output_tokens += result.output_tokens
                active_pacer.record_success()
                self.telemetry.current_rpm = active_pacer.rpm
                actual_tokens = result.input_tokens + result.output_tokens
                if actual_tokens > 0:
                    active_pacer.reconcile_tokens(actual_tokens - est_tokens)
                return result
        finally:
            if active_probe_breaker is not None:
                active_probe_breaker.release_half_open_probe()

        raise TranslationBackendError("Exhausted AI provider retries", retryable=True)
