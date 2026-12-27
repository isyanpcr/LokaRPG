"""Native async Batch API runner for Gemini and OpenAI (50% discount, resumable state)."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from lokarpg.translators.ai_client import AIProviderConfig, _to_gemini_schema, is_gemini_3_or_4

BATCH_API_SUPPORTED_PROVIDERS: frozenset[str] = frozenset({"gemini", "openai_compat"})
_BATCH_STATE_FILENAME = "batch_api_state.json"
_GEMINI_TERMINAL_OK = frozenset({"JOB_STATE_SUCCEEDED"})
_GEMINI_TERMINAL_FAIL = frozenset({"JOB_STATE_FAILED", "JOB_STATE_CANCELLED", "JOB_STATE_EXPIRED"})
_OPENAI_TERMINAL_OK = frozenset({"completed"})
_OPENAI_TERMINAL_FAIL = frozenset({"failed", "cancelled", "expired"})


def supports_native_batch_api(provider: str, base_url: str | None = None) -> bool:
    """Return True when the provider/endpoint supports Native Batch API."""
    if provider == "gemini":
        return True
    if provider == "openai_compat":
        if base_url is None or not base_url.strip():
            return True
        host = (urllib.parse.urlsplit(base_url.strip()).hostname or "").strip().lower()
        return host == "api.openai.com"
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

    async def run_batch_job(self, items: list[BatchJobItem]) -> dict[str, str]:
        """Run or resume a native batch job and return `{custom_id: response_text}`."""
        if not items:
            return {}
        async with httpx.AsyncClient(
            transport=self._transport,
            timeout=self.config.timeout_seconds or 120.0,
        ) as client:
            if self.config.provider == "gemini":
                return await self._run_gemini(client, items)
            return await self._run_openai(client, items)

    async def _run_gemini(
        self,
        client: httpx.AsyncClient,
        items: list[BatchJobItem],
    ) -> dict[str, str]:
        base = "https://generativelanguage.googleapis.com/v1beta"
        headers: dict[str, str] = {"Content-Type": "application/json"}
        secret = self._secret_key()
        if secret:
            headers["x-goog-api-key"] = secret

        state = self._load_state()
        batch_name = (
            str(state.get("batch_job_id", "")).strip()
            if state and state.get("provider") == "gemini" and state.get("status") != "completed"
            else ""
        )
        if not batch_name:
            requests_payload: list[dict[str, Any]] = []
            for it in items:
                gen_cfg: dict[str, Any] = {}
                if not is_gemini_3_or_4(self.config.model_id):
                    gen_cfg["temperature"] = self.config.temperature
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

            submit_url = f"{base}/models/{self.config.model_id}:batchGenerateContent"
            resp = await client.post(
                submit_url,
                headers=headers,
                json={
                    "batch": {"displayName": "lokarpg-batch", "inputConfig": {}},
                    "requests": requests_payload,
                },
            )
            resp.raise_for_status()
            batch_name = str(resp.json().get("name", "")).strip()
            if not batch_name:
                raise RuntimeError("Gemini Batch API response did not include a batch job name")
            self._save_state(
                {"provider": "gemini", "batch_job_id": batch_name, "status": "submitted"}
            )

        poll_url = f"{base}/{batch_name.lstrip('/')}"
        for _ in range(self.max_poll_attempts):
            poll_resp = await client.get(poll_url, headers=headers)
            poll_resp.raise_for_status()
            data = poll_resp.json()
            job_state = str((data.get("metadata") or {}).get("state") or data.get("state") or "")
            if job_state in _GEMINI_TERMINAL_OK:
                results = self._extract_gemini_results(data)
                self._save_state(
                    {"provider": "gemini", "batch_job_id": batch_name, "status": "completed"}
                )
                return results
            if job_state in _GEMINI_TERMINAL_FAIL:
                self._save_state(
                    {"provider": "gemini", "batch_job_id": batch_name, "status": job_state}
                )
                raise RuntimeError(f"Gemini Batch API job failed with state {job_state}")
            if self.poll_interval_s > 0:
                await asyncio.sleep(self.poll_interval_s)
        raise TimeoutError(f"Gemini Batch API job timed out while polling {batch_name}")

    @staticmethod
    def _extract_gemini_results(data: dict[str, Any]) -> dict[str, str]:
        out: dict[str, str] = {}
        inlined_root = (data.get("response") or {}).get("inlinedResponses") or {}
        entries = (
            inlined_root.get("inlinedResponses", [])
            if isinstance(inlined_root, dict)
            else inlined_root
        )
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            key = str((entry.get("metadata") or {}).get("key", ""))
            candidates = (entry.get("response") or {}).get("candidates") or []
            if not key or not candidates:
                continue
            parts = ((candidates[0].get("content") or {}).get("parts")) or []
            text = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict))
            out[key] = text
        return out

    async def _run_openai(
        self,
        client: httpx.AsyncClient,
        items: list[BatchJobItem],
    ) -> dict[str, str]:
        base = (self.config.base_url or "https://api.openai.com/v1").rstrip("/")
        auth_headers: dict[str, str] = {}
        secret = self._secret_key()
        if secret:
            auth_headers["Authorization"] = f"Bearer {secret}"

        state = self._load_state()
        batch_id = (
            str(state.get("batch_job_id", "")).strip()
            if state
            and state.get("provider") == "openai_compat"
            and state.get("status") != "completed"
            else ""
        )
        if not batch_id:
            jsonl_lines: list[str] = []
            for it in items:
                messages: list[dict[str, str]] = []
                if it.system_prompt:
                    messages.append({"role": "system", "content": it.system_prompt})
                messages.append({"role": "user", "content": it.user_prompt})
                body: dict[str, Any] = {
                    "model": self.config.model_id,
                    "messages": messages,
                    "temperature": self.config.temperature,
                }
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
            input_file_id = str(upload_resp.json().get("id", "")).strip()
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
            batch_id = str(batch_resp.json().get("id", "")).strip()
            if not batch_id:
                raise RuntimeError("OpenAI Batches API did not return a batch id")
            self._save_state(
                {"provider": "openai_compat", "batch_job_id": batch_id, "status": "submitted"}
            )

        poll_url = f"{base}/batches/{batch_id}"
        for _ in range(self.max_poll_attempts):
            poll_resp = await client.get(poll_url, headers=auth_headers)
            poll_resp.raise_for_status()
            data = poll_resp.json()
            status = str(data.get("status", ""))
            if status in _OPENAI_TERMINAL_OK:
                output_file_id = str(data.get("output_file_id", "")).strip()
                if not output_file_id:
                    raise RuntimeError(f"OpenAI batch {batch_id} completed without output_file_id")
                dl_resp = await client.get(
                    f"{base}/files/{output_file_id}/content",
                    headers=auth_headers,
                )
                dl_resp.raise_for_status()
                results = self._extract_openai_results(dl_resp.text)
                self._save_state(
                    {"provider": "openai_compat", "batch_job_id": batch_id, "status": "completed"}
                )
                return results
            if status in _OPENAI_TERMINAL_FAIL:
                self._save_state(
                    {"provider": "openai_compat", "batch_job_id": batch_id, "status": status}
                )
                raise RuntimeError(f"OpenAI Batch API job failed with status {status}")
            if self.poll_interval_s > 0:
                await asyncio.sleep(self.poll_interval_s)
        raise TimeoutError(f"OpenAI Batch API job timed out while polling {batch_id}")

    @staticmethod
    def _extract_openai_results(jsonl_text: str) -> dict[str, str]:
        out: dict[str, str] = {}
        for line in jsonl_text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except ValueError:
                continue
            cid = str(obj.get("custom_id", ""))
            choices = ((obj.get("response") or {}).get("body") or {}).get("choices") or []
            if not cid or not choices:
                continue
            msg = choices[0].get("message") or {}
            content = msg.get("content")
            if isinstance(content, str):
                out[cid] = content
        return out
