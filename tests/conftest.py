from __future__ import annotations

from collections.abc import Iterator

import pytest

from lokarpg.translators.ai_client import clear_thinking_param_unsupported_cache


@pytest.fixture(autouse=True)
def _reset_thinking_param_unsupported_cache() -> Iterator[None]:
    clear_thinking_param_unsupported_cache()
    yield
    clear_thinking_param_unsupported_cache()
