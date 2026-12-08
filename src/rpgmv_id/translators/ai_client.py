"""AI provider HTTP client, secret redaction, model guards, and cost estimator."""

from __future__ import annotations

import asyncio
import importlib.util
import math
import random
import re
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Self

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from rpgmv_id.models import AIProviderKind, CostEstimate, TranslationItem
from rpgmv_id.translators.base import (
    AsyncRateLimiter,
    CircuitBreaker,
    TranslationBackendError,
)

AIStage = Literal["profiler", "translator"]
AIOutputFormat = Literal["auto", "json_schema", "jsonl", "plain_text"]

PRICING_TABLE_DATE = "2026-12"
_RATE_LIMIT_STATUSES = frozenset({429, 503})
_GEMINI_BLOCK_FINISH_REASONS = frozenset(
    {"SAFETY", "PROHIBITED_CONTENT", "RECITATION", "BLOCKLIST", "SPII"}
)

_DEFAULT_BASE_URLS: dict[AIProviderKind, str] = {
    "openai_compat": "https://api.openai.com/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "groq": "https://api.groq.com/openai/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
    "ollama": "http://localhost:11434",
}

ENV_KEY_BY_PROVIDER: dict[str, tuple[str, ...]] = {
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "deepseek": ("DEEPSEEK_API_KEY",),
    "groq": ("GROQ_API_KEY",),
    "openrouter": ("OPENROUTER_API_KEY",),
    "openai_compat": ("OPENAI_API_KEY",),
    "ollama": (),
}

DEFAULT_MODEL_BY_PROVIDER: dict[AIProviderKind, str] = {
    "gemini": "gemini-2.5-flash-lite",
    "deepseek": "deepseek-flash",
    "groq": "openai/gpt-oss-20b",
    "openrouter": "google/gemini-2.5-flash-lite",
    "openai_compat": "gpt-4o-mini",
    "ollama": "qwen3:8b",
}

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.IGNORECASE | re.DOTALL)
_CODE_FENCE_RE = re.compile(r"^```(?:jsonl?|text)?\s*|\s*```$", re.IGNORECASE)
_SECRET_TOKEN_RE = re.compile(
    r"(?:Bearer\s+[A-Za-z0-9._+/=-]{6,}"
    r"|sk-(?:or-v1-|proj-)?[A-Za-z0-9._-]{8,}"
    r"|AIza[0-9A-Za-z_-]{8,}"
    r"|gsk_[A-Za-z0-9]{8,}"
    r"|hf_[A-Za-z0-9]{8,}"
    r"|ghp_[A-Za-z0-9]{8,}"
    r"|gho_[A-Za-z0-9]{8,}"
    r"|github_pat_[A-Za-z0-9_]{8,})",
    re.IGNORECASE,
)
_QUERY_TOKEN_RE = re.compile(
    r"([?&](?:token|access_token|api_key|key)=)([^&\s\"']+)",
    re.IGNORECASE,
)
_HEADER_KV_RE = re.compile(
    r"((?:x-goog-api-key|x-local-token|authorization)\s*[=:]\s*(?:Bearer\s+)?)([^\s,;]+)",
    re.IGNORECASE,
)
_TEXT_REFUSAL_RE = re.compile(
    r"^\s*(?:As\s+an\s+AI\b"
    r"|(?:I(?:'m|\s+am)?\s+sorry,?\s+(?:but\s+)?)?"
    r"I\s+(?:cannot|can't|am\s+unable\s+to)\s+"
    r"(?:translate|assist|help|process|fulfill|complete|continue)\b"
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


_PROVIDER_DEFAULT_PRICING: dict[AIProviderKind, _ModelPricing] = {
    "gemini": _ModelPricing(0.10, 0.40, 0.10, 0.40, cache_hit_factor=0.25),
    "deepseek": _ModelPricing(0.15, 0.60, 0.30, 1.20, cache_hit_factor=0.25),
    "groq": _ModelPricing(0.17, 0.36, 0.17, 0.36, cache_hit_factor=1.0),
    "openrouter": _ModelPricing(0.15, 0.60, 0.30, 1.20, cache_hit_factor=0.5),
    "openai_compat": _ModelPricing(0.15, 0.60, 0.15, 0.60, cache_hit_factor=0.5),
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


class AIProviderConfig(BaseModel):
    """Validated configuration for cloud or local Ollama AI providers."""

    model_config = ConfigDict(frozen=True)

    provider: AIProviderKind
    model_id: str
    api_key: SecretStr | None = None
    base_url: str | None = None
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    concurrency: int | None = Field(default=None, ge=1)
    timeout_seconds: float | None = Field(default=None, gt=0.0)
    output_format: AIOutputFormat = "auto"

    def resolved_concurrency(self) -> int:
        """Return safe worker concurrency (Ollama defaults strictly to 1)."""
        if self.concurrency is not None:
            return self.concurrency
        return 1 if self.provider == "ollama" else 3

    def resolved_timeout(self) -> float:
        """Return per-request HTTP timeout in seconds."""
        if self.timeout_seconds is not None:
            return self.timeout_seconds
        return 120.0 if self.provider == "ollama" else 60.0

    def resolved_base_url(self) -> str:
        """Return normalized endpoint base URL without trailing slash."""
        raw = self.base_url or _DEFAULT_BASE_URLS[self.provider]
        return raw.rstrip("/")

    def to_safe_config(self) -> dict[str, Any]:
        """Serialize non-secret provider metadata cleanly for SQLite job logs."""
        return {
            "provider": self.provider,
            "model_id": self.model_id,
            "base_url": self.resolved_base_url(),
            "temperature": self.temperature,
            "concurrency": self.resolved_concurrency(),
            "timeout_seconds": self.resolved_timeout(),
            "output_format": self.output_format,
            "auth_configured": self.api_key is not None,
        }


class AIChatResult(BaseModel):
    """Normalized provider chat completion result including safety signals."""

    model_config = ConfigDict(frozen=True)

    text: str
    refused: bool = False
    refusal_reason: str | None = None
    refusal_detail: str = ""
    input_tokens: int = 0
    output_tokens: int = 0


def is_translategemma(model_id: str) -> bool:
    """Return True if the target model is an Ollama translategemma adapter."""
    return "translategemma" in model_id.strip().lower()


def is_thinking_ollama_model(model_id: str) -> bool:
    """Return True for Ollama reasoning families that need `think: false` suppression."""
    lower = model_id.strip().lower()
    return "qwen3" in lower or "gemma4" in lower


def strip_think_blocks(text: str) -> str:
    """Strip any stray `<think>...</think>` blocks emitted by local reasoning models."""
    return _THINK_BLOCK_RE.sub("", text).strip()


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


def sanitize_error_text(text: str, secret_value: str | None = None) -> str:
    """Redact API keys and auth tokens from diagnostics or error strings."""
    cleaned = text
    if secret_value:
        cleaned = cleaned.replace(secret_value, "[REDACTED]")
    cleaned = _SECRET_TOKEN_RE.sub("[REDACTED]", cleaned)
    cleaned = _HEADER_KV_RE.sub(r"\1[REDACTED]", cleaned)
    return _QUERY_TOKEN_RE.sub(r"\1[REDACTED]", cleaned)


def _lookup_pricing(provider: AIProviderKind, model_id: str) -> _ModelPricing:
    if provider == "ollama":
        return _PROVIDER_DEFAULT_PRICING["ollama"]
    lower = model_id.lower()
    if "gemini-2.5-flash-lite" in lower:
        return _PROVIDER_DEFAULT_PRICING["gemini"]
    if "deepseek-flash" in lower or "deepseek" in lower:
        return _PROVIDER_DEFAULT_PRICING["deepseek"]
    if "gpt-oss-20b" in lower:
        return _PROVIDER_DEFAULT_PRICING["groq"]
    return _PROVIDER_DEFAULT_PRICING[provider]


def _has_tiktoken() -> bool:
    return importlib.util.find_spec("tiktoken") is not None


def _encode_tokens_with_tiktoken(text: str, model_id: str) -> int:
    import tiktoken  # type: ignore[import-not-found]

    try:
        enc = tiktoken.encoding_for_model(model_id)
    except KeyError:
        enc = tiktoken.get_encoding("cl100k_base")
    return len(enc.encode(text))


def count_tokens_estimate(
    text: str,
    model_id: str = "",
    *,
    use_tiktoken: bool | None = None,
) -> tuple[int, Literal["tiktoken", "heuristic"]]:
    """Count tokens using tiktoken if available, else the calibrated 3.8 chars/token rule."""
    has_tt = _has_tiktoken() if use_tiktoken is None else use_tiktoken
    backend: Literal["tiktoken", "heuristic"] = "tiktoken" if has_tt else "heuristic"
    if not text:
        return 0, backend
    if has_tt:
        return _encode_tokens_with_tiktoken(text, model_id), backend
    return max(1, math.ceil(len(text) / 3.8)), backend


def estimate_translation_cost(
    units: Sequence[TranslationItem] | Sequence[str],
    *,
    provider: AIProviderKind,
    model_id: str,
    batch_size: int = 20,
    system_prompt_tokens: int = 600,
    glossary_tokens_per_batch: int = 120,
    context_window_tokens: int = 180,
) -> CostEstimate:
    """Estimate input/output tokens and min/max USD cost before executing AI translation."""
    texts = [u.source_text if isinstance(u, TranslationItem) else str(u) for u in units]
    pricing = _lookup_pricing(provider, model_id)
    has_tt = _has_tiktoken()
    backend: Literal["tiktoken", "heuristic"] = "tiktoken" if has_tt else "heuristic"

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
        )

    eff_batch = max(1, batch_size)
    num_batches = math.ceil(len(texts) / eff_batch)

    source_tokens = 0
    for text in texts:
        toks, _ = count_tokens_estimate(text, model_id, use_tiktoken=has_tt)
        source_tokens += toks

    static_prefix_per_batch = max(0, system_prompt_tokens) + max(0, glossary_tokens_per_batch)
    dynamic_input_tokens = source_tokens + num_batches * max(0, context_window_tokens)
    total_input_tokens = dynamic_input_tokens + num_batches * static_prefix_per_batch

    # Prefix caching discounts the static system/profile prefix from batch 2 onward.
    discounted_prefix_tokens = static_prefix_per_batch + (
        max(0, num_batches - 1) * static_prefix_per_batch * pricing.cache_hit_factor
    )
    min_effective_input_tokens = dynamic_input_tokens + discounted_prefix_tokens

    wrapper_overhead = 8 * len(texts)
    out_min = round(source_tokens * 1.25) + wrapper_overhead
    out_max = round(source_tokens * 1.40) + wrapper_overhead

    min_usd = (
        (min_effective_input_tokens / 1_000_000.0) * pricing.in_min_per_1m
        + (out_min / 1_000_000.0) * pricing.out_min_per_1m
    )
    max_usd = (
        (total_input_tokens / 1_000_000.0) * pricing.in_max_per_1m
        + (out_max / 1_000_000.0) * pricing.out_max_per_1m
    )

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
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        rng: Callable[[], float] = random.random,
        max_retries: int = 2,
    ) -> None:
        self.config = config
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            transport=transport,
            timeout=config.resolved_timeout(),
        )
        self.circuit_breaker = circuit_breaker or CircuitBreaker(clock=clock, rng=rng)
        self.rate_limiter = rate_limiter or AsyncRateLimiter(
            max_concurrency=config.resolved_concurrency(),
            min_delay=0.0,
            max_delay=0.0,
            sleep_fn=sleep_fn,
            clock=clock,
            rng=rng,
        )
        self._sleep_fn = sleep_fn
        self._rng = rng
        self.max_retries = max(0, max_retries)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the owned AsyncClient."""
        if self._owns_client:
            await self._client.aclose()

    def _secret_value(self) -> str | None:
        return self.config.api_key.get_secret_value() if self.config.api_key else None

    def _build_request(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        stage: AIStage,
        json_schema: dict[str, Any] | None,
        schema_name: str,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        base_url = self.config.resolved_base_url()
        headers: dict[str, str] = {"Content-Type": "application/json"}
        secret = self._secret_value()

        if self.config.provider == "gemini":
            if secret:
                headers["x-goog-api-key"] = secret
            url = f"{base_url}/models/{self.config.model_id}:generateContent"
            gen_cfg: dict[str, Any] = {"temperature": self.config.temperature}
            if json_schema is not None:
                gen_cfg["responseMimeType"] = "application/json"
                gen_cfg["responseSchema"] = _to_gemini_schema(json_schema)
            body: dict[str, Any] = {
                "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                "generationConfig": gen_cfg,
            }
            if system_prompt:
                body["systemInstruction"] = {"parts": [{"text": system_prompt}]}
            return url, headers, body

        if self.config.provider == "ollama":
            url = f"{base_url}/api/chat"
            num_ctx = 16384 if stage == "profiler" else 8192
            messages: list[dict[str, str]] = []
            if system_prompt:
                messages.append({"role": "system", "content": system_prompt})
            messages.append({"role": "user", "content": user_prompt})
            body = {
                "model": self.config.model_id,
                "messages": messages,
                "stream": False,
                "keep_alive": "10m",
                "options": {
                    "num_ctx": num_ctx,
                    "temperature": self.config.temperature,
                },
            }
            if is_thinking_ollama_model(self.config.model_id):
                body["think"] = False
            if json_schema is not None and not is_translategemma(self.config.model_id):
                body["format"] = json_schema
            return url, headers, body

        # OpenAI-compatible Chat Completions (DeepSeek, Groq, OpenRouter, custom OpenAI-compat).
        if secret:
            headers["Authorization"] = f"Bearer {secret}"
        url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": user_prompt})
        body = {
            "model": self.config.model_id,
            "messages": messages,
            "temperature": self.config.temperature,
        }
        if json_schema is not None:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": schema_name,
                    "strict": True,
                    "schema": json_schema,
                },
            }
            if self.config.provider == "openrouter":
                body["provider"] = {"require_parameters": True}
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
            prompt_fb = data.get("promptFeedback")
            if isinstance(prompt_fb, dict) and prompt_fb.get("blockReason"):
                return AIChatResult(
                    text="",
                    refused=True,
                    refusal_reason="gemini_prompt_blocked",
                    refusal_detail=str(prompt_fb.get("blockReason")),
                )
            candidates = data.get("candidates")
            if not isinstance(candidates, list) or not candidates:
                return AIChatResult(
                    text="",
                    refused=True,
                    refusal_reason="gemini_empty_candidates",
                    refusal_detail="No candidates returned",
                )
            cand = candidates[0] if isinstance(candidates[0], dict) else {}
            finish_reason = str(cand.get("finishReason", ""))
            if finish_reason in _GEMINI_BLOCK_FINISH_REASONS:
                return AIChatResult(
                    text="",
                    refused=True,
                    refusal_reason="gemini_finish_blocked",
                    refusal_detail=finish_reason,
                )
            content = cand.get("content") if isinstance(cand.get("content"), dict) else {}
            parts = content.get("parts") if isinstance(content.get("parts"), list) else []
            text_chunks = [
                str(p["text"])
                for p in parts
                if isinstance(p, dict)
                and not p.get("thought")
                and isinstance(p.get("text"), str)
            ]
            joined = "".join(text_chunks).strip()
            usage = data.get("usageMetadata") if isinstance(data.get("usageMetadata"), dict) else {}
            in_toks = int(usage.get("promptTokenCount", 0) or 0)
            out_toks = int(usage.get("candidatesTokenCount", 0) or 0)
            return self._finalize_parsed_text(joined, in_toks, out_toks)

        if self.config.provider == "ollama":
            msg = data.get("message") if isinstance(data.get("message"), dict) else {}
            raw_content = msg.get("content")
            text = strip_think_blocks(raw_content) if isinstance(raw_content, str) else ""
            in_toks = int(data.get("prompt_eval_count", 0) or 0)
            out_toks = int(data.get("eval_count", 0) or 0)
            return self._finalize_parsed_text(text, in_toks, out_toks)

        # OpenAI-compatible (plus Anthropic stop_reason proxy normalization).
        if data.get("stop_reason") == "refusal":
            return AIChatResult(
                text="",
                refused=True,
                refusal_reason="anthropic_refusal",
                refusal_detail="stop_reason=refusal",
            )
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            return AIChatResult(
                text="",
                refused=True,
                refusal_reason="empty_choices",
                refusal_detail="No choices returned",
            )
        choice = choices[0] if isinstance(choices[0], dict) else {}
        finish_reason = choice.get("finish_reason")
        if finish_reason == "content_filter":
            return AIChatResult(
                text="",
                refused=True,
                refusal_reason="openai_content_filter",
                refusal_detail="finish_reason=content_filter",
            )
        if choice.get("stop_reason") == "refusal":
            return AIChatResult(
                text="",
                refused=True,
                refusal_reason="anthropic_refusal",
                refusal_detail="stop_reason=refusal",
            )
        message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
        refusal_field = message.get("refusal")
        if isinstance(refusal_field, str) and refusal_field.strip():
            return AIChatResult(
                text="",
                refused=True,
                refusal_reason="openai_message_refusal",
                refusal_detail=refusal_field.strip(),
            )
        raw_content = message.get("content")
        text = strip_think_blocks(raw_content) if isinstance(raw_content, str) else ""
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        in_toks = int(usage.get("prompt_tokens", 0) or 0)
        out_toks = int(usage.get("completion_tokens", 0) or 0)
        return self._finalize_parsed_text(text, in_toks, out_toks)

    def _finalize_parsed_text(self, text: str, in_toks: int, out_toks: int) -> AIChatResult:
        if not text.strip():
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

        url, headers, body = self._build_request(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            stage=stage,
            json_schema=json_schema,
            schema_name=schema_name,
        )
        secret = self._secret_value()

        for attempt in range(self.max_retries + 1):
            self.circuit_breaker.ensure_closed()
            async with self.rate_limiter:
                try:
                    resp = await self._client.post(url, headers=headers, json=body)
                except httpx.HTTPError as exc:
                    msg = sanitize_error_text(str(exc), secret)
                    raise TranslationBackendError(f"AI transport error: {msg}") from None

            if resp.status_code in _RATE_LIMIT_STATUSES:
                self.circuit_breaker.record_failure()
                if self.circuit_breaker.state == "open" or attempt >= self.max_retries:
                    raise TranslationBackendError(
                        f"AI provider rate limited (HTTP {resp.status_code})",
                        status_code=resp.status_code,
                        retryable=True,
                    )
                backoff = min(8.0, 1.0 * (2**attempt)) + 0.25 * self._rng()
                await self._sleep_fn(backoff)
                continue

            if resp.status_code >= 500 or resp.status_code != 200:
                snippet = sanitize_error_text(resp.text, secret)[:200]
                raise TranslationBackendError(
                    f"AI provider HTTP {resp.status_code}: {snippet}",
                    status_code=resp.status_code,
                    retryable=resp.status_code >= 500,
                )

            try:
                payload = resp.json()
            except ValueError as exc:
                raise TranslationBackendError("AI provider returned non-JSON HTTP body") from exc

            self.circuit_breaker.record_success()
            return self._parse_response(payload)

        raise TranslationBackendError("Exhausted AI provider retries", retryable=True)
