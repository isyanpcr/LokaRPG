from __future__ import annotations

import asyncio
import inspect
import os
import shutil
import time
from collections.abc import Awaitable, Callable, Iterator
from typing import TypeVar

import pytest

from lokarpg.translators.ai_client import clear_thinking_param_unsupported_cache

_T = TypeVar("_T")


def wait_until(
    predicate: Callable[[], _T],
    *,
    timeout: float = 10.0,
    interval: float = 0.01,
    message: str = "",
) -> _T:
    deadline = time.monotonic() + timeout
    while True:
        result = predicate()
        if result:
            return result
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            detail = f": {message}" if message else ""
            raise AssertionError(f"wait_until timed out after {timeout:.2f}s{detail}")
        time.sleep(min(interval, remaining))


async def async_wait_until(
    predicate: Callable[[], _T | Awaitable[_T]],
    *,
    timeout: float = 10.0,
    interval: float = 0.01,
    message: str = "",
) -> _T:
    deadline = time.monotonic() + timeout
    while True:
        result = predicate()
        if inspect.isawaitable(result):
            result = await result
        if result:
            return result
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            detail = f": {message}" if message else ""
            raise AssertionError(f"async_wait_until timed out after {timeout:.2f}s{detail}")
        await asyncio.sleep(min(interval, remaining))


def require_node() -> str:
    node_bin = shutil.which("node")
    if node_bin is not None:
        return node_bin
    if os.environ.get("CI", "").lower() == "true":
        raise AssertionError("node is required in CI but not found in PATH")
    pytest.skip("node not available in PATH")


@pytest.fixture(autouse=True)
def _reset_thinking_param_unsupported_cache() -> Iterator[None]:
    clear_thinking_param_unsupported_cache()
    yield
    clear_thinking_param_unsupported_cache()
