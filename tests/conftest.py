from __future__ import annotations

import asyncio
import inspect
import logging
import os
import shutil
import time
from collections.abc import Awaitable, Callable, Iterator
from typing import Any, TypeVar

import pytest

from lokarpg import cli as cli_mod
from lokarpg.translators.ai_client import clear_thinking_param_unsupported_cache
from lokarpg.translators.base import AsyncRateLimiter, TokenBucketPacer
from lokarpg.web.security import SecretRedactingFilter

_T = TypeVar("_T")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "real_pacing: opt out of fast virtual pacing in tests/conftest.py",
    )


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


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def _isolate_os_keyring(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("lokarpg.web.security._load_default_keyring", lambda: None)


@pytest.fixture(autouse=True)
def _cleanup_cli_secrets_and_redactors() -> Iterator[None]:
    cli_mod._ACTIVE_CLI_SECRETS.clear()
    try:
        yield
    finally:
        cli_mod._ACTIVE_CLI_SECRETS.clear()
        root_logger = logging.getLogger()
        root_logger.filters = [
            f for f in root_logger.filters if not isinstance(f, SecretRedactingFilter)
        ]
        for handler in root_logger.handlers:
            handler.filters = [
                f for f in handler.filters if not isinstance(f, SecretRedactingFilter)
            ]


@pytest.fixture(autouse=True)
def _fast_pacing(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if request.node.get_closest_marker("real_pacing") is not None:
        return

    orig_pacer_init = TokenBucketPacer.__init__
    orig_limiter_init = AsyncRateLimiter.__init__

    def _fast_pacer_init(self: TokenBucketPacer, *args: Any, **kwargs: Any) -> None:
        sleep_fn = kwargs.get("sleep_fn", asyncio.sleep)
        clock = kwargs.get("clock", time.monotonic)
        if sleep_fn is asyncio.sleep and clock is time.monotonic:
            now = [0.0]

            def _virtual_clock() -> float:
                return now[0]

            async def _virtual_sleep(dt: float) -> None:
                target = now[0] + max(0.0, dt)
                await asyncio.sleep(0)
                now[0] = max(now[0], target)

            kwargs["clock"] = _virtual_clock
            kwargs["sleep_fn"] = _virtual_sleep
        orig_pacer_init(self, *args, **kwargs)

    def _fast_limiter_init(self: AsyncRateLimiter, *args: Any, **kwargs: Any) -> None:
        sleep_fn = kwargs.get("sleep_fn", asyncio.sleep)
        clock = kwargs.get("clock", time.monotonic)
        if sleep_fn is asyncio.sleep and clock is time.monotonic:
            kwargs["min_delay"] = 0.0
            kwargs["max_delay"] = 0.0

            async def _noop_sleep(_dt: float) -> None:
                await asyncio.sleep(0)

            kwargs["sleep_fn"] = _noop_sleep
        orig_limiter_init(self, *args, **kwargs)

    monkeypatch.setattr(TokenBucketPacer, "__init__", _fast_pacer_init)
    monkeypatch.setattr(AsyncRateLimiter, "__init__", _fast_limiter_init)
