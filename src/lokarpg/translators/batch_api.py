"""Native async Batch API runner for Gemini and OpenAI (50% discount, resumable state)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from lokarpg.translators.ai_client import (
    _GEMINI_BLOCK_FINISH_REASONS,
    AIProviderConfig,
    _is_official_openai_base_url,
    _parse_official_openai_base_url,
    _to_gemini_schema,
    _validate_gemini_model_id,
    is_gemini_3_or_4,
    is_openai_reasoning_model,
    resolve_thinking_suppression,
)

logger = logging.getLogger(__name__)

BATCH_API_SUPPORTED_PROVIDERS: frozenset[str] = frozenset({"gemini", "openai_compat"})
_BATCH_STATE_FILENAME = "batch_api_state.json"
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


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".batch_state_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
        os.replace(tmp_name, path)
    except Exception:
        with_exc = Path(tmp_name)
        if with_exc.exists():
            with_exc.unlink(missing_ok=True)
        raise


class NativeBatchRunner:
    """Submit, poll, resume, and download results from Gemini or OpenAI Batch API."""

    def __init__(
        self,
        config: AIProviderConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        work_dir: Path | None = None,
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
        self.poll_interval_s = max(0.0, float(poll_interval_s))
        self.max_poll_attempts = max(1, int(max_poll_attempts))
        self.last_batch_refusals: dict[str, tuple[str, str]] = {}
        self.last_batch_truncated: dict[str, tuple[str, str]] = {}
        self.last_batch_usage: dict[str, int] = {
            "input_tokens": 0,
            "output_tokens": 0,
            "requests": 0,
        }

    @property
    def _state_path(self) -> Path | None:
        return self.work_dir / _BATCH_STATE_FILENAME if self.work_dir is not None else None

    def _load_state(self) -> dict[str, Any] | None:
        sp = self._state_path
        if sp is None or not sp.is_file():
            return None
        try:
            data = json.loads(sp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _save_state(self, state: dict[str, Any]) -> None:
        sp = self._state_path
        if sp is not None:
            _atomic_write_json(sp, state)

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
    ) -> dict[str, str]:
        """Run or resume a native batch job and return `{custom_id: response_text}`."""
        self.last_batch_refusals = {}
        self.last_batch_truncated = {}
        self.last_batch_usage = {"input_tokens": 0, "output_tokens": 0, "requests": 0}
        if not items:
            return {}
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError()
        async with httpx.AsyncClient(
            transport=self._transport,
            timeout=self.config.timeout_seconds or 120.0,
        ) as client:
            if self.config.provider == "gemini":
                return await self._run_gemini(client, items, cancel_event=cancel_event)
            return await self._run_openai(client, items, cancel_event=cancel_event)

    async def _run_gemini(
        self,
        client: httpx.AsyncClient,
        items: list[BatchJobItem],
        *,
        cancel_event: asyncio.Event | None = None,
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
        state = self._load_state()
        batch_name = (
            str(state.get("batch_job_id", "")).strip()
            if state
            and state.get("provider") == "gemini"
            and state.get("status") == "submitted"
            and state.get("items_hash") == items_hash
            and state.get("model_id") == self.config.model_id
            else ""
        )
        if not batch_name:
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
            resp = await client.post(
                submit_url,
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
            self._save_state(
                {
                    "provider": "gemini",
                    "batch_job_id": batch_name,
                    "status": "submitted",
                    "items_hash": items_hash,
                    "model_id": self.config.model_id,
                }
            )
        else:
            batch_name = _validate_batch_resource_id(
                batch_name, _GEMINI_BATCH_NAME_RE, "Gemini batch name"
            )

        poll_url = f"{base}/{batch_name}"
        for _ in range(self.max_poll_attempts):
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError()
            poll_resp = await client.get(poll_url, headers=headers)
            poll_resp.raise_for_status()
            data = poll_resp.json()
            if not isinstance(data, dict):
                raise TypeError("Gemini Batch API polling response must be a JSON object")
            meta_obj = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
            job_state = str(meta_obj.get("state") or data.get("state") or "")
            lro_done = bool(data.get("done"))
            has_lro_error = "error" in data and data.get("error") is not None
            lro_error = data.get("error")
            if job_state in _GEMINI_TERMINAL_FAIL or has_lro_error:
                fail_status = job_state or "BATCH_STATE_FAILED"
                self._save_state(
                    {
                        "provider": "gemini",
                        "batch_job_id": batch_name,
                        "status": fail_status,
                        "items_hash": items_hash,
                        "model_id": self.config.model_id,
                    }
                )
                raise RuntimeError(
                    f"Gemini Batch API job failed with state {fail_status}"
                    + (f": {lro_error}" if has_lro_error else "")
                )
            if job_state in _GEMINI_TERMINAL_OK or (lro_done and not has_lro_error):
                results, refusals, truncated, usage = self._extract_gemini_results_full(data)
                self.last_batch_refusals = refusals
                self.last_batch_truncated = truncated
                self.last_batch_usage = {
                    "input_tokens": usage["input_tokens"],
                    "output_tokens": usage["output_tokens"],
                    "requests": len(items),
                }
                self._save_state(
                    {
                        "provider": "gemini",
                        "batch_job_id": batch_name,
                        "status": "completed",
                        "items_hash": items_hash,
                        "model_id": self.config.model_id,
                    }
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
            usage_meta = entry_resp.get("usageMetadata")
            if isinstance(usage_meta, dict):
                in_toks = usage_meta.get("promptTokenCount")
                cand_toks = usage_meta.get("candidatesTokenCount")
                thought_toks = usage_meta.get("thoughtsTokenCount")
                if isinstance(in_toks, int) and not isinstance(in_toks, bool):
                    usage_totals["input_tokens"] += max(0, in_toks)
                if isinstance(cand_toks, int) and not isinstance(cand_toks, bool):
                    usage_totals["output_tokens"] += max(0, cand_toks)
                if isinstance(thought_toks, int) and not isinstance(thought_toks, bool):
                    usage_totals["output_tokens"] += max(0, thought_toks)
            prompt_fb = entry_resp.get("promptFeedback")
            if isinstance(prompt_fb, dict) and prompt_fb.get("blockReason"):
                refusals[key] = ("gemini_prompt_blocked", str(prompt_fb.get("blockReason")))
                continue
            candidates = entry_resp.get("candidates")
            if not isinstance(candidates, list) or not candidates:
                refusals[key] = ("gemini_empty_candidates", "No candidates returned")
                continue
            cand0 = candidates[0] if isinstance(candidates[0], dict) else {}
            finish_reason = str(cand0.get("finishReason", ""))
            if finish_reason in _GEMINI_BLOCK_FINISH_REASONS:
                refusals[key] = ("gemini_finish_blocked", finish_reason)
                continue
            if finish_reason == "MAX_TOKENS":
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
        state = self._load_state()
        batch_id = (
            str(state.get("batch_job_id", "")).strip()
            if state
            and state.get("provider") == "openai_compat"
            and state.get("status") == "submitted"
            and state.get("items_hash") == items_hash
            and state.get("model_id") == self.config.model_id
            else ""
        )
        if not batch_id:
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
            upload_resp = await client.post(
                f"{base}/files",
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

            batch_resp = await client.post(
                f"{base}/batches",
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
            self._save_state(
                {
                    "provider": "openai_compat",
                    "batch_job_id": batch_id,
                    "status": "submitted",
                    "items_hash": items_hash,
                    "model_id": self.config.model_id,
                }
            )
        else:
            batch_id = _validate_batch_resource_id(batch_id, _OPENAI_BATCH_ID_RE, "OpenAI batch id")

        poll_url = f"{base}/batches/{batch_id}"
        for _ in range(self.max_poll_attempts):
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError()
            poll_resp = await client.get(poll_url, headers=auth_headers)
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
                    self._save_state(
                        {
                            "provider": "openai_compat",
                            "batch_job_id": batch_id,
                            "status": "failed_no_output",
                            "items_hash": items_hash,
                            "model_id": self.config.model_id,
                        }
                    )
                    raise RuntimeError(f"OpenAI batch {batch_id} completed without output_file_id")
                try:
                    output_file_id = _validate_batch_resource_id(
                        output_file_id, _OPENAI_FILE_ID_RE, "OpenAI output file id"
                    )
                except ValueError:
                    self._save_state(
                        {
                            "provider": "openai_compat",
                            "batch_job_id": batch_id,
                            "status": "failed_invalid_output_file",
                            "items_hash": items_hash,
                            "model_id": self.config.model_id,
                        }
                    )
                    raise
                dl_resp = await client.get(
                    f"{base}/files/{output_file_id}/content",
                    headers=auth_headers,
                )
                dl_resp.raise_for_status()
                results, refusals, truncated, usage = self._extract_openai_results_full(
                    dl_resp.text
                )
                self.last_batch_refusals = refusals
                self.last_batch_truncated = truncated
                self.last_batch_usage = {
                    "input_tokens": usage["input_tokens"],
                    "output_tokens": usage["output_tokens"],
                    "requests": len(items),
                }
                self._save_state(
                    {
                        "provider": "openai_compat",
                        "batch_job_id": batch_id,
                        "status": "completed",
                        "items_hash": items_hash,
                        "model_id": self.config.model_id,
                    }
                )
                return results
            if status in _OPENAI_TERMINAL_FAIL:
                self._save_state(
                    {
                        "provider": "openai_compat",
                        "batch_job_id": batch_id,
                        "status": status,
                        "items_hash": items_hash,
                        "model_id": self.config.model_id,
                    }
                )
                raise RuntimeError(f"OpenAI Batch API job failed with status {status}")
            await self._sleep_or_cancel(cancel_event)
        raise TimeoutError(f"OpenAI Batch API job timed out while polling {batch_id}")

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
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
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
                continue
            if not cid:
                continue
            body_obj = resp_obj.get("body") if isinstance(resp_obj.get("body"), dict) else {}
            usage_obj = body_obj.get("usage")
            if isinstance(usage_obj, dict):
                p_toks = usage_obj.get("prompt_tokens")
                c_toks = usage_obj.get("completion_tokens")
                if isinstance(p_toks, int) and not isinstance(p_toks, bool):
                    usage_totals["input_tokens"] += max(0, p_toks)
                if isinstance(c_toks, int) and not isinstance(c_toks, bool):
                    usage_totals["output_tokens"] += max(0, c_toks)
            choices = body_obj.get("choices")
            if not isinstance(choices, list) or not choices:
                continue
            choice0 = choices[0] if isinstance(choices[0], dict) else {}
            finish_reason = choice0.get("finish_reason")
            if finish_reason == "content_filter":
                refusals[cid] = ("openai_content_filter", "finish_reason=content_filter")
                continue
            msg_raw = choice0.get("message")
            msg = msg_raw if isinstance(msg_raw, dict) else {}
            refusal = msg.get("refusal")
            if isinstance(refusal, str) and refusal.strip():
                refusals[cid] = ("openai_refusal", refusal.strip())
                continue
            if finish_reason == "length":
                truncated[cid] = ("openai_length", "finish_reason=length")
                continue
            content = msg.get("content")
            if isinstance(content, str):
                out[cid] = content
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
