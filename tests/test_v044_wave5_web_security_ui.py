"""TDD tests for v0.4.4 Wave 5: keyring downgrade flag, glossary drawer UX, storage & editor."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from lokarpg.web.security import CredentialStore
from lokarpg.web.server import create_app


class _FakeKeyring:
    def __init__(self, *, broken: bool = False) -> None:
        self.broken = broken
        self._data: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        if self.broken:
            raise RuntimeError("No keyring backend available")
        return self._data.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        if self.broken:
            raise RuntimeError("No keyring backend available")
        self._data[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        if self.broken:
            raise RuntimeError("No keyring backend available")
        self._data.pop((service, username), None)


def _run_async(coro):
    import asyncio

    return asyncio.run(coro)


def test_save_credential_exposes_downgraded_flag_when_keyring_unavailable() -> None:
    store = CredentialStore(keyring_backend=_FakeKeyring(broken=True), environ={})
    app = create_app(port=18470, session_token="tok-wave5", credential_store=store)
    headers = {"X-Local-Token": "tok-wave5", "Origin": "http://127.0.0.1:18470"}

    async def _run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client:
            r_down = await client.post(
                "/api/credentials",
                headers=headers,
                json={"provider": "gemini", "api_key": "fake-token-down-1", "persist": "keyring"},
            )
            r_sess = await client.post(
                "/api/credentials",
                headers=headers,
                json={"provider": "deepseek", "api_key": "fake-token-sess-1", "persist": "session"},
            )
            return r_down, r_sess

    r_down, r_sess = _run_async(_run())
    assert r_down.status_code == 200
    assert r_down.json()["downgraded"] is True
    assert r_down.json()["source"] == "session"

    assert r_sess.status_code == 200
    assert r_sess.json()["downgraded"] is False
    assert r_sess.json()["source"] == "session"


@pytest.mark.parametrize("broken", [True, False])
def test_add_pool_key_exposes_downgraded_flag(broken: bool) -> None:
    store = CredentialStore(keyring_backend=_FakeKeyring(broken=broken), environ={})
    app = create_app(port=18470, session_token="tok-wave5", credential_store=store)
    headers = {"X-Local-Token": "tok-wave5", "Origin": "http://127.0.0.1:18470"}

    async def _run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client:
            return await client.post(
                "/api/credentials/gemini/keys",
                headers=headers,
                json={"api_key": "fake-pool-token-1", "persist": "keyring"},
            )

    resp = _run_async(_run())
    assert resp.status_code == 200
    body = resp.json()
    assert body["downgraded"] is broken
    assert body["source"] == ("session" if broken else "keyring")


def test_static_js_security_and_nullish_coalescing_contracts() -> None:
    app_js = Path("src/lokarpg/web/static/app.js").read_text(encoding="utf-8")
    editor_js = Path("src/lokarpg/web/static/editor.js").read_text(encoding="utf-8")

    # persistSessionState must NOT write raw extraParamsText to sessionStorage.
    persist_start = app_js.index("function persistSessionState()")
    persist_end = app_js.index("function loadSessionState()")
    persist_body = app_js[persist_start:persist_end]
    # Ensure JSON.stringify payload sanitizes providerParams (without extraParamsText).
    payload_start = persist_body.index("const payloadStr = JSON.stringify(")
    payload_end = persist_body.index("window.sessionStorage.setItem")
    assert "providerParams: Object.fromEntries(" in persist_body[payload_start:payload_end]
    assert "extraParamsText" not in persist_body[payload_start:payload_end]

    # UI must handle saved.downgraded warning on both saveCredential and addPoolKeyForProvider.
    assert "saved.downgraded" in app_js

    # editor.js must use nullish coalescing so empty string "" is not swallowed by machine_text.
    assert 'unit.translated_text ?? unit.machine_text ?? ""' in editor_js
    assert 'unit.translated_text || unit.machine_text || ""' not in editor_js
