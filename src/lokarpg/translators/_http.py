"""Shared bounded HTTP response helpers for translator clients."""

from __future__ import annotations

from typing import Any

import httpx

from lokarpg.translators.base import TranslationBackendError


async def read_capped_response(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    max_bytes: int,
    error_prefix: str = "HTTP response",
    **kwargs: Any,
) -> httpx.Response:
    """Stream an HTTP response and abort with TranslationBackendError if it exceeds max_bytes."""
    async with client.stream(method, url, **kwargs) as resp:
        content_len = resp.headers.get("content-length")
        if content_len is not None:
            try:
                if int(content_len) > max_bytes:
                    raise TranslationBackendError(
                        f"{error_prefix} exceeded {max_bytes} byte limit",
                        status_code=resp.status_code,
                        fail_fast=True,
                    )
            except ValueError:
                pass
        chunks: list[bytes] = []
        total_bytes = 0
        async for chunk in resp.aiter_bytes():
            total_bytes += len(chunk)
            if total_bytes > max_bytes:
                raise TranslationBackendError(
                    f"{error_prefix} exceeded {max_bytes} byte limit",
                    status_code=resp.status_code,
                    fail_fast=True,
                )
            chunks.append(chunk)
        headers = httpx.Headers(
            [
                (k, v)
                for k, v in resp.headers.raw
                if k.lower() not in (b"content-encoding", b"transfer-encoding", b"content-length")
            ]
        )
        return httpx.Response(
            status_code=resp.status_code,
            headers=headers,
            content=b"".join(chunks),
            request=resp.request,
        )
