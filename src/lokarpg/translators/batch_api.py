"""Native async Batch API runner for Gemini and OpenAI (50% discount, resumable state)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from lokarpg.translators._http import _resolve_response_deadline, read_capped_response
from lokarpg.translators.ai_client import (
    _GEMINI_BLOCK_FINISH_REASONS,
    AIProviderConfig,
    _extract_gemini_usage_tokens,
    _extract_openai_usage_tokens,
    _is_official_openai_base_url,
    _parse_official_openai_base_url,
    _to_gemini_schema,
    _validate_gemini_model_id,
    is_gemini_3_or_4,
    is_openai_reasoning_model,
    resolve_thinking_suppression,
)
from lokarpg.translators.base import TranslationBackendError

logger = logging.getLogger(__name__)

BATCH_API_SUPPORTED_PROVIDERS: frozenset[str] = frozenset({"gemini", "openai_compat"})
_BATCH_STATE_FILENAME = "batch_api_state.json"
_BATCH_STATES_DIRNAME = "batch_states"
_MAX_BATCH_META_BYTES = 2 * 1024 * 1024
_MAX_GEMINI_BATCH_RESULT_BYTES = 64 * 1024 * 1024
_MAX_OPENAI_BATCH_RESULT_BYTES = 128 * 1024 * 1024
_MAX_OPENAI_JSONL_LINE_BYTES = 8 * 1024 * 1024
_MAX_BATCH_TOKEN_VALUE = 1_000_000_000
_SAFE_JOB_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_GEMINI_TERMINAL_OK = frozenset({"JOB_STATE_SUCCEEDED", "BATCH_STATE_SUCCEEDED"})
_GEMINI_TERMINAL_FAIL = frozenset(
    {
        "JOB_STATE_FAILED",
        "JOB_STATE_CANCELLED",
        "JOB_STATE_EXPIRED",
        "BATCH_STATE_FAILED",
        "BATCH_STATE_CANCELLED",
        "BATCH_STATE_EXPIRED",
    }
)
_OPENAI_TERMINAL_OK = frozenset({"completed"})
_OPENAI_TERMINAL_FAIL = frozenset({"failed", "cancelled", "expired"})
_GEMINI_BATCH_NAME_RE = re.compile(r"^batches/[A-Za-z0-9._-]+$")
_OPENAI_BATCH_ID_RE = re.compile(r"^batch_[A-Za-z0-9._-]+$")
_OPENAI_FILE_ID_RE = re.compile(r"^file-[A-Za-z0-9._-]+$")


def _validate_batch_resource_id(value: str, pattern: re.Pattern[str], label: str) -> str:
    cleaned = value.strip()
    if ".." in cleaned or not pattern.fullmatch(cleaned):
        raise ValueError(f"Invalid {label}: {cleaned!r}")
    return cleaned


def _clamp_token(value: int) -> int:
    return max(0, min(_MAX_BATCH_TOKEN_VALUE, value))


def _sanitize_job_id(job_id: str) -> str:
    cleaned = job_id.strip() if isinstance(job_id, str) else ""
    if (
        not cleaned
        or "\x00" in cleaned
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or not _SAFE_JOB_ID_RE.fullmatch(cleaned)
    ):
        raise ValueError(f"Invalid batch job_id: {job_id!r}")
    if len(cleaned) > 64:
        digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:16]
        return f"{cleaned[:47]}-{digest}"
    return cleaned


def deterministic_batch_custom_id(
    job_id: str,
    unit_ids: Sequence[str],
    prompt_fingerprint: str = "",
) -> str:
    """Return a deterministic batch custom_id formatted as `b-<sha256[:16]>`."""
    raw = json.dumps(
        [job_id, list(unit_ids), prompt_fingerprint],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return f"b-{hashlib.sha256(raw).hexdigest()[:16]}"


def _normalize_openai_batch_base_url(base_url: str | None) -> str:
    return _parse_official_openai_base_url(base_url)


def _compute_items_hash(
    items: Sequence[BatchJobItem],
    model_id: str,
    *,
    temperature: float | None = None,
    base_url: str | None = None,
) -> str:
    payload: dict[str, Any] = {
        "model_id": model_id,
        "temperature": temperature,
        "base_url": (base_url or "").strip().rstrip("/"),
        "items": [
            [
                it.custom_id,
                it.system_prompt,
                it.user_prompt,
                it.response_schema,
            ]
            for it in items
        ],
    }
    raw = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def supports_native_batch_api(provider: str, base_url: str | None = None) -> bool:
    """Return True when the provider/endpoint supports Native Batch API."""
    if provider == "gemini":
        return True
    if provider == "openai_compat":
        return _is_official_openai_base_url(base_url)
    return False


@dataclass(frozen=True, slots=True)
class BatchJobItem:
    """Single prompt request submitted inside a native Gemini/OpenAI Batch API job."""

    custom_id: str
    system_prompt: str
    user_prompt: str
    response_schema: dict[str, Any] | None = None


def _atomic_write_json(
    path: Path,
    payload: dict[str, Any],
    *,
    base_dir: Path | None = None,
) -> None:
    from lokarpg.web.security import (
        InputValidationError,
        _is_reparse_or_symlink,
        assert_safe_workspace_path,
    )

    if base_dir is not None:
        path = assert_safe_workspace_path(path, base_dir, label="batch state")
    else:
        for ancestor in (path, *path.parents):
            if ancestor == ancestor.parent:
                break
            if _is_reparse_or_symlink(ancestor):
                raise InputValidationError(f"batch state traverses symlink or junction: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".batch_state_", suffix=".tmp", dir=str(path.parent))
    fd_owned = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd_owned = True
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        if not fd_owned:
            with suppress(OSError):
                os.close(fd)
        with suppress(OSError):
            Path(tmp_name).unlink(missing_ok=True)
        raise


class _BorrowedAsyncTransport(httpx.AsyncBaseTransport):
    """Non-owning wrapper so closing an AsyncClient never closes caller-owned transport."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        return None


class NativeBatchRunner:
    """Submit, poll, resume, and download results from Gemini or OpenAI Batch API."""

    def __init__(
        self,
        config: AIProviderConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        work_dir: Path | None = None,
        job_id: str | None = None,
        poll_interval_s: float = 15.0,
        max_poll_attempts: int = 240,
    ) -> None:
        if not supports_native_batch_api(config.provider, config.base_url):
            raise ValueError(
                f"Provider '{config.provider}' tidak mendukung Native Batch API. "
                "Gunakan 'gemini' atau 'openai_compat' (api.openai.com)."
            )
        self.config = config
        self._transport = transport
        self.work_dir = work_dir
        self.job_id = job_id
        self._safe_job_id: str | None = _sanitize_job_id(job_id) if job_id is not None else None
        self.poll_interval_s = max(0.0, float(poll_interval_s))
        self.max_poll_attempts = max(1, int(max_poll_attempts))
        self.last_batch_refusals: dict[str, tuple[str, str]] = {}
        self.last_batch_truncated: dict[str, tuple[str, str]] = {}
        self.last_batch_status: str = ""
        self.last_missing_cids: tuple[str, ...] = ()
        self.last_batch_usage: dict[str, int] = {
            "input_tokens": 0,
            "output_tokens": 0,
            "requests": 0,
        }

    def _validate_state_path(self, path: Path, *, label: str) -> Path:
        from lokarpg.web.security import assert_safe_workspace_path

        if self.work_dir is None:
            return path
        return assert_safe_workspace_path(path, self.work_dir, label=label)

    @property
    def _state_path(self) -> Path | None:
        if self.work_dir is None:
            return None
        return self._validate_state_path(
            self.work_dir / _BATCH_STATE_FILENAME,
            label=_BATCH_STATE_FILENAME,
        )

    def _state_path_for(self, provider: str, items_hash: str) -> Path | None:
        if self.work_dir is None:
            return None
        if self._safe_job_id is None:
            return self._validate_state_path(
                self.work_dir / _BATCH_STATE_FILENAME,
                label=_BATCH_STATE_FILENAME,
            )
        state_dir = self._validate_state_path(
            self.work_dir / _BATCH_STATES_DIRNAME,
            label=_BATCH_STATES_DIRNAME,
        )
        return self._validate_state_path(
            state_dir / f"{self._safe_job_id}.{provider}.{items_hash[:12]}.json",
            label="batch state manifest",
        )

    def _load_state_at(self, path: Path | None) -> dict[str, Any] | None:
        if path is None:
            return None
        safe_path = self._validate_state_path(path, label="batch state")
        if not safe_path.is_file():
            return None
        try:
            data = json.loads(safe_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _save_state_at(self, path: Path | None, state: dict[str, Any]) -> None:
        if path is not None:
            safe_path = self._validate_state_path(path, label="batch state")
            _atomic_write_json(safe_path, state, base_dir=self.work_dir)

    def _load_state(self) -> dict[str, Any] | None:
        return self._load_state_at(self._state_path)

    def _save_state(self, state: dict[str, Any]) -> None:
        self._save_state_at(self._state_path, state)

    def _build_state_payload(
        self,
        *,
        provider: str,
        batch_job_id: str,
        status: str,
        items_hash: str,
        output_file_id: str | None = None,
        custom_id_units: Mapping[str, Sequence[str]] | None = None,
    ) -> dict[str, Any]:
        if self.job_id is None:
            payload: dict[str, Any] = {
                "provider": provider,
                "batch_job_id": batch_job_id,
                "status": status,
                "items_hash": items_hash,
                "model_id": self.config.model_id,
            }
            if output_file_id:
                payload["output_file_id"] = output_file_id
            return payload
        return {
            "version": 2,
            "job_id": self.job_id,
            "provider": provider,
            "batch_job_id": batch_job_id,
            "output_file_id": output_file_id or None,
            "status": status,
            "items_hash": items_hash,
            "model_id": self.config.model_id,
            "custom_id_units": (
                {k: list(v) for k, v in custom_id_units.items()}
                if custom_id_units is not None
                else {}
            ),
        }

    async def _reconcile_other_submitted_states(
        self,
        client: httpx.AsyncClient,
        *,
        provider: str,
        current_items_hash: str,
        base: str,
        headers: dict[str, str],
        cancel_event: asyncio.Event | None = None,
    ) -> None:
        if self.work_dir is None or self._safe_job_id is None:
            return
        state_dir = self._validate_state_path(
            self.work_dir / _BATCH_STATES_DIRNAME,
            label=_BATCH_STATES_DIRNAME,
        )
        if not state_dir.is_dir():
            return
        pattern = f"{self._safe_job_id}.{provider}.*.json"
        for cand_path in sorted(state_dir.glob(pattern)):
            safe_cand = self._validate_state_path(cand_path, label="batch state manifest")
            data = self._load_state_at(safe_cand)
            if not data:
                continue
            if data.get("job_id") != self.job_id or data.get("provider") != provider:
                continue
            if data.get("items_hash") == current_items_hash:
                continue
            prev_status = str(data.get("status", ""))
            if prev_status not in ("submitted", "download_failed"):
                continue
            old_job_id = str(data.get("batch_job_id") or "").strip()
            if not old_job_id:
                continue
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError()
            if provider == "gemini":
                old_job_id = _validate_batch_resource_id(
                    old_job_id, _GEMINI_BATCH_NAME_RE, "Gemini batch name"
                )
                poll_url = f"{base}/{old_job_id}"
                max_bytes = _MAX_GEMINI_BATCH_RESULT_BYTES
                err_prefix = "Gemini Batch reconcile response"
            else:
                old_job_id = _validate_batch_resource_id(
                    old_job_id, _OPENAI_BATCH_ID_RE, "OpenAI batch id"
                )
                poll_url = f"{base}/batches/{old_job_id}"
                max_bytes = _MAX_BATCH_META_BYTES
                err_prefix = "OpenAI Batch reconcile response"
            resp = await read_capped_response(
                client,
                "GET",
                poll_url,
                max_bytes=max_bytes,
                error_prefix=err_prefix,
                headers=headers,
            )
            resp.raise_for_status()
            body = resp.json()
            if not isinstance(body, dict):
                raise TypeError(f"{err_prefix} must be a JSON object")
            if provider == "gemini":
                meta_obj = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
                job_state = str(meta_obj.get("state") or body.get("state") or "")
                lro_done = bool(body.get("done"))
                has_lro_error = "error" in body and body.get("error") is not None
                if job_state in _GEMINI_TERMINAL_FAIL or has_lro_error:
                    data["status"] = job_state or "BATCH_STATE_FAILED"
                    self._save_state_at(safe_cand, data)
                    continue
                if job_state in _GEMINI_TERMINAL_OK or (lro_done and not has_lro_error):
                    data["status"] = "completed_reconciled"
                    self._save_state_at(safe_cand, data)
                    continue
                raise TranslationBackendError(
                    f"Active Gemini batch job {old_job_id} is still running "
                    f"(state={job_state or 'in_progress'}). Reconcile before submitting a new job.",
                    fail_fast=True,
                )
            oai_status = str(body.get("status", ""))
            if oai_status in _OPENAI_TERMINAL_FAIL:
                data["status"] = oai_status
                self._save_state_at(safe_cand, data)
                continue
            if oai_status in _OPENAI_TERMINAL_OK:
                data["status"] = "completed_reconciled"
                out_fid = str(body.get("output_file_id") or "").strip()
                if out_fid:
                    data["output_file_id"] = out_fid
                self._save_state_at(safe_cand, data)
                continue
            raise TranslationBackendError(
                f"Active OpenAI batch job {old_job_id} is still running "
                f"(status={oai_status or 'in_progress'}). Reconcile before submitting a new job.",
                fail_fast=True,
            )

    def _secret_key(self) -> str:
        return self.config.api_key.get_secret_value().strip() if self.config.api_key else ""

    async def _sleep_or_cancel(self, cancel_event: asyncio.Event | None) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError()
        if self.poll_interval_s <= 0:
            return
        if cancel_event is None:
            await asyncio.sleep(self.poll_interval_s)
            return
        try:
            await asyncio.wait_for(cancel_event.wait(), timeout=self.poll_interval_s)
        except TimeoutError:
            return
        raise asyncio.CancelledError()

    async def run_batch_job(
        self,
        items: list[BatchJobItem],
        *,
        cancel_event: asyncio.Event | None = None,
        custom_id_units: Mapping[str, Sequence[str]] | None = None,
    ) -> dict[str, str]:
        """Run or resume a native batch job and return `{custom_id: response_text}`."""
        self.last_batch_refusals = {}
        self.last_batch_truncated = {}
        self.last_batch_status = ""
        self.last_missing_cids = ()
        self.last_batch_usage = {"input_tokens": 0, "output_tokens": 0, "requests": 0}
        if not items:
            return {}
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError()
        client_transport = (
            _BorrowedAsyncTransport(self._transport) if self._transport is not None else None
        )
        async with httpx.AsyncClient(
            transport=client_transport,
            timeout=self.config.timeout_seconds or 120.0,
        ) as client:
            if self.config.provider == "gemini":
                return await self._run_gemini(
                    client,
                    items,
                    cancel_event=cancel_event,
                    custom_id_units=custom_id_units,
                )
            return await self._run_openai(
                client,
                items,
                cancel_event=cancel_event,
                custom_id_units=custom_id_units,
            )

    async def _run_gemini(
        self,
        client: httpx.AsyncClient,
        items: list[BatchJobItem],
        *,
        cancel_event: asyncio.Event | None = None,
        custom_id_units: Mapping[str, Sequence[str]] | None = None,
    ) -> dict[str, str]:
        base = "https://generativelanguage.googleapis.com/v1beta"
        headers: dict[str, str] = {"Content-Type": "application/json"}
        secret = self._secret_key()
        if secret:
            headers["x-goog-api-key"] = secret

        items_hash = _compute_items_hash(
            items,
            self.config.model_id,
            temperature=self.config.temperature,
            base_url=base,
        )
        state_path = self._state_path_for("gemini", items_hash)
        state = self._load_state_at(state_path)
        resumable_statuses = (
            ("submitted", "download_failed", "completed")
            if self.job_id is not None
            else ("submitted", "download_failed")
        )
        batch_name = (
            str(state.get("batch_job_id", "")).strip()
            if state
            and (
                state.get("job_id") is None
                if self.job_id is None
                else state.get("job_id") == self.job_id
            )
            and state.get("provider") == "gemini"
            and state.get("status") in resumable_statuses
            and state.get("items_hash") == items_hash
            and state.get("model_id") == self.config.model_id
            else ""
        )
        persisted_units: Mapping[str, Sequence[str]] | None = (
            custom_id_units
            if custom_id_units is not None
            else (
                state.get("custom_id_units")
                if state and isinstance(state.get("custom_id_units"), dict)
                else None
            )
        )
        if not batch_name:
            await self._reconcile_other_submitted_states(
                client,
                provider="gemini",
                current_items_hash=items_hash,
                base=base,
                headers=headers,
                cancel_event=cancel_event,
            )
            suppression = resolve_thinking_suppression(self.config.provider, self.config.model_id)
            requests_payload: list[dict[str, Any]] = []
            for it in items:
                gen_cfg: dict[str, Any] = {}
                if not is_gemini_3_or_4(self.config.model_id):
                    gen_cfg["temperature"] = self.config.temperature
                if suppression is not None and suppression[0] == "generationConfig.thinkingConfig":
                    gen_cfg["thinkingConfig"] = suppression[1]
                if it.response_schema is not None:
                    gen_cfg["responseMimeType"] = "application/json"
                    gen_cfg["responseSchema"] = _to_gemini_schema(it.response_schema)
                req_obj: dict[str, Any] = {
                    "contents": [{"role": "user", "parts": [{"text": it.user_prompt}]}],
                }
                if it.system_prompt:
                    req_obj["systemInstruction"] = {"parts": [{"text": it.system_prompt}]}
                if gen_cfg:
                    req_obj["generationConfig"] = gen_cfg
                requests_payload.append({"metadata": {"key": it.custom_id}, "request": req_obj})

            safe_model_id = _validate_gemini_model_id(self.config.model_id)
            submit_url = f"{base}/models/{safe_model_id}:batchGenerateContent"
            resp = await read_capped_response(
                client,
                "POST",
                submit_url,
                max_bytes=_MAX_BATCH_META_BYTES,
                error_prefix="Gemini Batch submit response",
                headers=headers,
                json={
                    "batch": {
                        "displayName": "lokarpg-batch",
                        "inputConfig": {"requests": {"requests": requests_payload}},
                    }
                },
            )
            resp.raise_for_status()
            resp_json = resp.json()
            if not isinstance(resp_json, dict):
                raise RuntimeError("Gemini Batch API response must be a JSON object")
            raw_batch_name = str(resp_json.get("name", "")).strip()
            if not raw_batch_name:
                raise RuntimeError("Gemini Batch API response did not include a batch job name")
            batch_name = _validate_batch_resource_id(
                raw_batch_name, _GEMINI_BATCH_NAME_RE, "Gemini batch name"
            )
            self._save_state_at(
                state_path,
                self._build_state_payload(
                    provider="gemini",
                    batch_job_id=batch_name,
                    status="submitted",
                    items_hash=items_hash,
                    custom_id_units=persisted_units,
                ),
            )
        else:
            batch_name = _validate_batch_resource_id(
                batch_name, _GEMINI_BATCH_NAME_RE, "Gemini batch name"
            )

        poll_url = f"{base}/{batch_name}"
        for _ in range(self.max_poll_attempts):
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError()
            try:
                poll_resp = await read_capped_response(
                    client,
                    "GET",
                    poll_url,
                    max_bytes=_MAX_GEMINI_BATCH_RESULT_BYTES,
                    error_prefix="Gemini Batch poll response",
                    headers=headers,
                )
                poll_resp.raise_for_status()
                data = poll_resp.json()
            except (TranslationBackendError, httpx.HTTPError, TimeoutError, OSError, ValueError):
                self._save_state_at(
                    state_path,
                    self._build_state_payload(
                        provider="gemini",
                        batch_job_id=batch_name,
                        status="download_failed",
                        items_hash=items_hash,
                        custom_id_units=persisted_units,
                    ),
                )
                raise
            if not isinstance(data, dict):
                raise TypeError("Gemini Batch API polling response must be a JSON object")
            meta_obj = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
            job_state = str(meta_obj.get("state") or data.get("state") or "")
            lro_done = bool(data.get("done"))
            has_lro_error = "error" in data and data.get("error") is not None
            lro_error = data.get("error")
            if job_state in _GEMINI_TERMINAL_FAIL or has_lro_error:
                fail_status = job_state or "BATCH_STATE_FAILED"
                self._save_state_at(
                    state_path,
                    self._build_state_payload(
                        provider="gemini",
                        batch_job_id=batch_name,
                        status=fail_status,
                        items_hash=items_hash,
                        custom_id_units=persisted_units,
                    ),
                )
                raise RuntimeError(
                    f"Gemini Batch API job failed with state {fail_status}"
                    + (f": {lro_error}" if has_lro_error else "")
                )
            if job_state in _GEMINI_TERMINAL_OK or (lro_done and not has_lro_error):
                results, refusals, truncated, usage = self._extract_gemini_results_full(data)
                missing_cids = tuple(
                    it.custom_id
                    for it in items
                    if it.custom_id not in results
                    and it.custom_id not in refusals
                    and it.custom_id not in truncated
                )
                final_status = "completed_partial" if missing_cids else "completed"
                self.last_batch_refusals = refusals
                self.last_batch_truncated = truncated
                self.last_batch_status = final_status
                self.last_missing_cids = missing_cids
                self.last_batch_usage = {
                    "input_tokens": _clamp_token(usage["input_tokens"]),
                    "output_tokens": _clamp_token(usage["output_tokens"]),
                    "requests": len(items),
                }
                self._save_state_at(
                    state_path,
                    self._build_state_payload(
                        provider="gemini",
                        batch_job_id=batch_name,
                        status=final_status,
                        items_hash=items_hash,
                        custom_id_units=persisted_units,
                    ),
                )
                return results
            await self._sleep_or_cancel(cancel_event)
        raise TimeoutError(f"Gemini Batch API job timed out while polling {batch_name}")

    @staticmethod
    def _extract_gemini_results_full(
        data: dict[str, Any],
    ) -> tuple[
        dict[str, str], dict[str, tuple[str, str]], dict[str, tuple[str, str]], dict[str, int]
    ]:
        out: dict[str, str] = {}
        refusals: dict[str, tuple[str, str]] = {}
        truncated: dict[str, tuple[str, str]] = {}
        usage_totals = {"input_tokens": 0, "output_tokens": 0}
        resp_root = data.get("response") if isinstance(data.get("response"), dict) else {}
        out_root = data.get("output") if isinstance(data.get("output"), dict) else {}
        resp_out_root = resp_root.get("output") if isinstance(resp_root.get("output"), dict) else {}
        inlined_root = (
            resp_root.get("inlinedResponses")
            or resp_out_root.get("inlinedResponses")
            or out_root.get("inlinedResponses")
            or {}
        )
        entries = (
            inlined_root.get("inlinedResponses", [])
            if isinstance(inlined_root, dict)
            else inlined_root
        )
        if not isinstance(entries, list):
            return out, refusals, truncated, usage_totals
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            meta_raw = entry.get("metadata")
            raw_key = meta_raw.get("key") if isinstance(meta_raw, dict) else None
            key = raw_key.strip() if isinstance(raw_key, str) else ""
            item_err = entry.get("error")
            if item_err is not None:
                logger.warning("Gemini batch item %s failed: %s", key or "<unknown>", item_err)
                continue
            if not key:
                continue
            entry_resp = entry.get("response") if isinstance(entry.get("response"), dict) else {}
            in_toks, out_toks = _extract_gemini_usage_tokens(entry_resp)
            usage_totals["input_tokens"] = _clamp_token(
                usage_totals["input_tokens"] + _clamp_token(in_toks)
            )
            usage_totals["output_tokens"] = _clamp_token(
                usage_totals["output_tokens"] + _clamp_token(out_toks)
            )
            prompt_fb = entry_resp.get("promptFeedback")
            if isinstance(prompt_fb, dict) and prompt_fb.get("blockReason"):
                out.pop(key, None)
                truncated.pop(key, None)
                refusals[key] = ("gemini_prompt_blocked", str(prompt_fb.get("blockReason")))
                continue
            candidates = entry_resp.get("candidates")
            if not isinstance(candidates, list) or not candidates:
                out.pop(key, None)
                truncated.pop(key, None)
                refusals[key] = ("gemini_empty_candidates", "No candidates returned")
                continue
            cand0 = candidates[0] if isinstance(candidates[0], dict) else {}
            finish_reason = str(cand0.get("finishReason", ""))
            if finish_reason in _GEMINI_BLOCK_FINISH_REASONS:
                out.pop(key, None)
                truncated.pop(key, None)
                refusals[key] = ("gemini_finish_blocked", finish_reason)
                continue
            if finish_reason == "MAX_TOKENS":
                out.pop(key, None)
                refusals.pop(key, None)
                truncated[key] = ("gemini_max_tokens", "MAX_TOKENS")
                continue
            content_obj = cand0.get("content")
            if not isinstance(content_obj, dict):
                continue
            parts = content_obj.get("parts")
            if not isinstance(parts, list) or not parts:
                continue
            text = "".join(
                str(p["text"])
                for p in parts
                if isinstance(p, dict) and not p.get("thought") and isinstance(p.get("text"), str)
            )
            refusals.pop(key, None)
            truncated.pop(key, None)
            out[key] = text
        return out, refusals, truncated, usage_totals

    @staticmethod
    def _extract_gemini_results_detailed(
        data: dict[str, Any],
    ) -> tuple[dict[str, str], dict[str, tuple[str, str]], dict[str, int]]:
        out, refusals, _truncated, usage_totals = NativeBatchRunner._extract_gemini_results_full(
            data
        )
        return out, refusals, usage_totals

    @staticmethod
    def _extract_gemini_results(data: dict[str, Any]) -> dict[str, str]:
        out, _, _ = NativeBatchRunner._extract_gemini_results_detailed(data)
        return out

    async def _run_openai(
        self,
        client: httpx.AsyncClient,
        items: list[BatchJobItem],
        *,
        cancel_event: asyncio.Event | None = None,
        custom_id_units: Mapping[str, Sequence[str]] | None = None,
    ) -> dict[str, str]:
        base = _normalize_openai_batch_base_url(self.config.base_url)
        auth_headers: dict[str, str] = {}
        secret = self._secret_key()
        if secret:
            auth_headers["Authorization"] = f"Bearer {secret}"

        items_hash = _compute_items_hash(
            items,
            self.config.model_id,
            temperature=self.config.temperature,
            base_url=base,
        )
        state_path = self._state_path_for("openai_compat", items_hash)
        state = self._load_state_at(state_path)
        resumable_statuses = (
            ("submitted", "download_failed", "completed")
            if self.job_id is not None
            else ("submitted", "download_failed")
        )
        state_matches = bool(
            state
            and (
                state.get("job_id") is None
                if self.job_id is None
                else state.get("job_id") == self.job_id
            )
            and state.get("provider") == "openai_compat"
            and state.get("items_hash") == items_hash
            and state.get("model_id") == self.config.model_id
        )
        persisted_units: Mapping[str, Sequence[str]] | None = (
            custom_id_units
            if custom_id_units is not None
            else (
                state.get("custom_id_units")
                if state and isinstance(state.get("custom_id_units"), dict)
                else None
            )
        )
        batch_id = (
            str(state.get("batch_job_id", "")).strip()
            if state_matches and state and state.get("status") in resumable_statuses
            else ""
        )
        resume_output_file_id = (
            str(state.get("output_file_id") or "").strip()
            if (
                state_matches
                and state
                and batch_id
                and (
                    state.get("status") == "download_failed"
                    or (self.job_id is not None and state.get("status") == "completed")
                )
            )
            else ""
        )
        if not batch_id:
            await self._reconcile_other_submitted_states(
                client,
                provider="openai_compat",
                current_items_hash=items_hash,
                base=base,
                headers=auth_headers,
                cancel_event=cancel_event,
            )
            jsonl_lines: list[str] = []
            suppression = resolve_thinking_suppression(self.config.provider, self.config.model_id)
            from lokarpg.translators.ai_client import is_gpt6_luna_model

            omit_temp = is_openai_reasoning_model(self.config.model_id) or is_gpt6_luna_model(
                self.config.model_id
            )
            for it in items:
                messages: list[dict[str, str]] = []
                if it.system_prompt:
                    messages.append({"role": "system", "content": it.system_prompt})
                messages.append({"role": "user", "content": it.user_prompt})
                body: dict[str, Any] = {
                    "model": self.config.model_id,
                    "messages": messages,
                }
                if not omit_temp:
                    body["temperature"] = self.config.temperature
                if suppression is not None:
                    body[suppression[0]] = suppression[1]
                if it.response_schema is not None:
                    body["response_format"] = {
                        "type": "json_schema",
                        "json_schema": {
                            "name": "translation_batch",
                            "strict": True,
                            "schema": it.response_schema,
                        },
                    }
                jsonl_lines.append(
                    json.dumps(
                        {
                            "custom_id": it.custom_id,
                            "method": "POST",
                            "url": "/v1/chat/completions",
                            "body": body,
                        },
                        ensure_ascii=False,
                    )
                )
            file_bytes = "\n".join(jsonl_lines).encode("utf-8")
            upload_resp = await read_capped_response(
                client,
                "POST",
                f"{base}/files",
                max_bytes=_MAX_BATCH_META_BYTES,
                error_prefix="OpenAI Files upload response",
                headers=auth_headers,
                data={"purpose": "batch"},
                files={"file": ("batch_input.jsonl", file_bytes, "application/jsonl")},
            )
            upload_resp.raise_for_status()
            upload_json = upload_resp.json()
            if not isinstance(upload_json, dict):
                raise RuntimeError("OpenAI Files API response must be a JSON object")
            input_file_id = str(upload_json.get("id", "")).strip()
            if not input_file_id:
                raise RuntimeError("OpenAI Files API did not return an input file id")

            batch_resp = await read_capped_response(
                client,
                "POST",
                f"{base}/batches",
                max_bytes=_MAX_BATCH_META_BYTES,
                error_prefix="OpenAI Batches submit response",
                headers={**auth_headers, "Content-Type": "application/json"},
                json={
                    "input_file_id": input_file_id,
                    "endpoint": "/v1/chat/completions",
                    "completion_window": "24h",
                },
            )
            batch_resp.raise_for_status()
            batch_json = batch_resp.json()
            if not isinstance(batch_json, dict):
                raise RuntimeError("OpenAI Batches API response must be a JSON object")
            raw_batch_id = str(batch_json.get("id", "")).strip()
            if not raw_batch_id:
                raise RuntimeError("OpenAI Batches API did not return a batch id")
            batch_id = _validate_batch_resource_id(
                raw_batch_id, _OPENAI_BATCH_ID_RE, "OpenAI batch id"
            )
            self._save_state_at(
                state_path,
                self._build_state_payload(
                    provider="openai_compat",
                    batch_job_id=batch_id,
                    status="submitted",
                    items_hash=items_hash,
                    custom_id_units=persisted_units,
                ),
            )
        else:
            batch_id = _validate_batch_resource_id(batch_id, _OPENAI_BATCH_ID_RE, "OpenAI batch id")

        async def _download_and_finalize(output_file_id: str) -> dict[str, str]:
            try:
                results, refusals, truncated, usage = await self._stream_openai_jsonl_results(
                    client,
                    f"{base}/files/{output_file_id}/content",
                    headers=auth_headers,
                    cancel_event=cancel_event,
                )
            except (TranslationBackendError, httpx.HTTPError, TimeoutError, OSError, ValueError):
                self._save_state_at(
                    state_path,
                    self._build_state_payload(
                        provider="openai_compat",
                        batch_job_id=batch_id,
                        output_file_id=output_file_id,
                        status="download_failed",
                        items_hash=items_hash,
                        custom_id_units=persisted_units,
                    ),
                )
                raise
            missing_cids = tuple(
                it.custom_id
                for it in items
                if it.custom_id not in results
                and it.custom_id not in refusals
                and it.custom_id not in truncated
            )
            final_status = "completed_partial" if missing_cids else "completed"
            self.last_batch_refusals = refusals
            self.last_batch_truncated = truncated
            self.last_batch_status = final_status
            self.last_missing_cids = missing_cids
            self.last_batch_usage = {
                "input_tokens": _clamp_token(usage["input_tokens"]),
                "output_tokens": _clamp_token(usage["output_tokens"]),
                "requests": len(items),
            }
            self._save_state_at(
                state_path,
                self._build_state_payload(
                    provider="openai_compat",
                    batch_job_id=batch_id,
                    output_file_id=output_file_id,
                    status=final_status,
                    items_hash=items_hash,
                    custom_id_units=persisted_units,
                ),
            )
            return results

        if resume_output_file_id:
            valid_out_fid = _validate_batch_resource_id(
                resume_output_file_id, _OPENAI_FILE_ID_RE, "OpenAI output file id"
            )
            return await _download_and_finalize(valid_out_fid)

        poll_url = f"{base}/batches/{batch_id}"
        for _ in range(self.max_poll_attempts):
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError()
            poll_resp = await read_capped_response(
                client,
                "GET",
                poll_url,
                max_bytes=_MAX_BATCH_META_BYTES,
                error_prefix="OpenAI Batch poll response",
                headers=auth_headers,
            )
            poll_resp.raise_for_status()
            data = poll_resp.json()
            if not isinstance(data, dict):
                raise TypeError("OpenAI Batch API polling response must be a JSON object")
            status = str(data.get("status", ""))
            if status in _OPENAI_TERMINAL_OK:
                error_file_id = str(data.get("error_file_id") or "").strip()
                if error_file_id:
                    logger.warning(
                        "OpenAI batch %s reported error_file_id=%s",
                        batch_id,
                        error_file_id,
                    )
                output_file_id = str(data.get("output_file_id") or "").strip()
                if not output_file_id:
                    self._save_state_at(
                        state_path,
                        self._build_state_payload(
                            provider="openai_compat",
                            batch_job_id=batch_id,
                            status="failed_no_output",
                            items_hash=items_hash,
                            custom_id_units=persisted_units,
                        ),
                    )
                    raise RuntimeError(f"OpenAI batch {batch_id} completed without output_file_id")
                try:
                    output_file_id = _validate_batch_resource_id(
                        output_file_id, _OPENAI_FILE_ID_RE, "OpenAI output file id"
                    )
                except ValueError:
                    self._save_state_at(
                        state_path,
                        self._build_state_payload(
                            provider="openai_compat",
                            batch_job_id=batch_id,
                            status="failed_invalid_output_file",
                            items_hash=items_hash,
                            custom_id_units=persisted_units,
                        ),
                    )
                    raise
                return await _download_and_finalize(output_file_id)
            if status in _OPENAI_TERMINAL_FAIL:
                self._save_state_at(
                    state_path,
                    self._build_state_payload(
                        provider="openai_compat",
                        batch_job_id=batch_id,
                        status=status,
                        items_hash=items_hash,
                        custom_id_units=persisted_units,
                    ),
                )
                raise RuntimeError(f"OpenAI Batch API job failed with status {status}")
            await self._sleep_or_cancel(cancel_event)
        raise TimeoutError(f"OpenAI Batch API job timed out while polling {batch_id}")

    @staticmethod
    def _process_openai_jsonl_line(
        line: str,
        out: dict[str, str],
        refusals: dict[str, tuple[str, str]],
        truncated: dict[str, tuple[str, str]],
        usage_totals: dict[str, int],
    ) -> None:
        stripped = line.strip()
        if not stripped:
            return
        try:
            obj = json.loads(stripped)
        except ValueError:
            return
        if not isinstance(obj, dict):
            return
        raw_cid = obj.get("custom_id")
        cid = raw_cid.strip() if isinstance(raw_cid, str) else ""
        item_err = obj.get("error")
        resp_raw = obj.get("response")
        resp_obj = resp_raw if isinstance(resp_raw, dict) else {}
        status_code = resp_obj.get("status_code")
        if item_err is not None or (isinstance(status_code, int) and status_code >= 400):
            logger.warning(
                "OpenAI batch item %s failed (status=%s): %s",
                cid or "<unknown>",
                status_code,
                item_err,
            )
            return
        if not cid:
            return
        body_obj = resp_obj.get("body") if isinstance(resp_obj.get("body"), dict) else {}
        in_toks, out_toks = _extract_openai_usage_tokens(body_obj)
        usage_totals["input_tokens"] = _clamp_token(
            usage_totals["input_tokens"] + _clamp_token(in_toks)
        )
        usage_totals["output_tokens"] = _clamp_token(
            usage_totals["output_tokens"] + _clamp_token(out_toks)
        )
        choices = body_obj.get("choices")
        if not isinstance(choices, list) or not choices:
            return
        choice0 = choices[0] if isinstance(choices[0], dict) else {}
        finish_reason = choice0.get("finish_reason")
        if finish_reason == "content_filter":
            out.pop(cid, None)
            truncated.pop(cid, None)
            refusals[cid] = ("openai_content_filter", "finish_reason=content_filter")
            return
        msg_raw = choice0.get("message")
        msg = msg_raw if isinstance(msg_raw, dict) else {}
        refusal = msg.get("refusal")
        if isinstance(refusal, str) and refusal.strip():
            out.pop(cid, None)
            truncated.pop(cid, None)
            refusals[cid] = ("openai_refusal", refusal.strip())
            return
        if finish_reason == "length":
            out.pop(cid, None)
            refusals.pop(cid, None)
            truncated[cid] = ("openai_length", "finish_reason=length")
            return
        content = msg.get("content")
        if isinstance(content, str):
            refusals.pop(cid, None)
            truncated.pop(cid, None)
            out[cid] = content

    @classmethod
    async def _stream_openai_jsonl_results(
        cls,
        client: httpx.AsyncClient,
        url: str,
        *,
        headers: dict[str, str],
        cancel_event: asyncio.Event | None = None,
    ) -> tuple[
        dict[str, str], dict[str, tuple[str, str]], dict[str, tuple[str, str]], dict[str, int]
    ]:
        out: dict[str, str] = {}
        refusals: dict[str, tuple[str, str]] = {}
        truncated: dict[str, tuple[str, str]] = {}
        usage_totals = {"input_tokens": 0, "output_tokens": 0}
        deadline = _resolve_response_deadline(client, None)
        async with asyncio.timeout(deadline):
            async with client.stream("GET", url, headers=headers) as resp:
                resp.raise_for_status()
                enc = (resp.headers.get("content-encoding") or "").strip().lower()
                content_len = resp.headers.get("content-length")
                if content_len is not None and (not enc or enc == "identity"):
                    try:
                        if int(content_len) > _MAX_OPENAI_BATCH_RESULT_BYTES:
                            raise TranslationBackendError(
                                "OpenAI Batch JSONL exceeded "
                                f"{_MAX_OPENAI_BATCH_RESULT_BYTES} byte limit",
                                status_code=resp.status_code,
                                fail_fast=True,
                            )
                    except ValueError:
                        pass
                total_bytes = 0
                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    if cancel_event is not None and cancel_event.is_set():
                        raise asyncio.CancelledError()
                    total_bytes += len(chunk)
                    if total_bytes > _MAX_OPENAI_BATCH_RESULT_BYTES:
                        raise TranslationBackendError(
                            "OpenAI Batch JSONL exceeded "
                            f"{_MAX_OPENAI_BATCH_RESULT_BYTES} byte limit",
                            status_code=resp.status_code,
                            fail_fast=True,
                        )
                    buf.extend(chunk)
                    while True:
                        nl_idx = buf.find(b"\n")
                        if nl_idx == -1:
                            if len(buf) > _MAX_OPENAI_JSONL_LINE_BYTES:
                                raise TranslationBackendError(
                                    "OpenAI Batch JSONL line exceeded "
                                    f"{_MAX_OPENAI_JSONL_LINE_BYTES} byte limit",
                                    status_code=resp.status_code,
                                    fail_fast=True,
                                )
                            break
                        raw_line = bytes(buf[:nl_idx])
                        del buf[: nl_idx + 1]
                        if len(raw_line) > _MAX_OPENAI_JSONL_LINE_BYTES:
                            raise TranslationBackendError(
                                "OpenAI Batch JSONL line exceeded "
                                f"{_MAX_OPENAI_JSONL_LINE_BYTES} byte limit",
                                status_code=resp.status_code,
                                fail_fast=True,
                            )
                        cls._process_openai_jsonl_line(
                            raw_line.decode("utf-8"),
                            out,
                            refusals,
                            truncated,
                            usage_totals,
                        )
                if buf:
                    if len(buf) > _MAX_OPENAI_JSONL_LINE_BYTES:
                        raise TranslationBackendError(
                            "OpenAI Batch JSONL line exceeded "
                            f"{_MAX_OPENAI_JSONL_LINE_BYTES} byte limit",
                            status_code=resp.status_code,
                            fail_fast=True,
                        )
                    cls._process_openai_jsonl_line(
                        buf.decode("utf-8"),
                        out,
                        refusals,
                        truncated,
                        usage_totals,
                    )
        return out, refusals, truncated, usage_totals

    @staticmethod
    def _extract_openai_results_full(
        jsonl_text: str,
    ) -> tuple[
        dict[str, str], dict[str, tuple[str, str]], dict[str, tuple[str, str]], dict[str, int]
    ]:
        out: dict[str, str] = {}
        refusals: dict[str, tuple[str, str]] = {}
        truncated: dict[str, tuple[str, str]] = {}
        usage_totals = {"input_tokens": 0, "output_tokens": 0}
        for line in jsonl_text.splitlines():
            NativeBatchRunner._process_openai_jsonl_line(
                line,
                out,
                refusals,
                truncated,
                usage_totals,
            )
        return out, refusals, truncated, usage_totals

    @staticmethod
    def _extract_openai_results_detailed(
        jsonl_text: str,
    ) -> tuple[dict[str, str], dict[str, tuple[str, str]], dict[str, int]]:
        out, refusals, _truncated, usage_totals = NativeBatchRunner._extract_openai_results_full(
            jsonl_text
        )
        return out, refusals, usage_totals

    @staticmethod
    def _extract_openai_results(jsonl_text: str) -> dict[str, str]:
        out, _, _ = NativeBatchRunner._extract_openai_results_detailed(jsonl_text)
        return out
