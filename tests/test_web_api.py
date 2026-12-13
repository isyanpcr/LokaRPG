from __future__ import annotations

import asyncio
import io
import json
import logging
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import openpyxl
import pytest

from lokarpg.cli import main as cli_main
from lokarpg.core.validator import verify_structure_invariant
from lokarpg.engines.rm_json.inspector import inspect_project, read_mv_json
from lokarpg.web.job_manager import JobManager
from lokarpg.web.security import (
    CredentialStore,
    SecretRedactingFilter,
    UnsafeArchiveError,
    find_available_port,
    safe_extract_zip,
)
from lokarpg.web.server import create_app

FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "sample_mv_game"


def _copy_fixture_game(dst_root: Path) -> Path:
    src_data = FIXTURE_ROOT / "www" / "data"
    dst_www = dst_root / "www"
    (dst_www / "data").mkdir(parents=True)
    (dst_www / "js" / "plugins").mkdir(parents=True)
    (dst_www / "fonts").mkdir(parents=True)

    for src_file in src_data.glob("*.json"):
        (dst_www / "data" / src_file.name).write_bytes(src_file.read_bytes())

    for rel in (Path("js") / "plugins.js", Path("fonts") / "gamefont.css"):
        src_p = FIXTURE_ROOT / "www" / rel
        if src_p.is_file():
            (dst_www / rel).write_bytes(src_p.read_bytes())
    return dst_root


def _build_fixture_zip_bytes(*, flat_root: bool = False) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for src_file in (FIXTURE_ROOT / "www" / "data").glob("*.json"):
            arc_name = src_file.name if flat_root else f"www/data/{src_file.name}"
            zf.writestr(arc_name, src_file.read_bytes())
        if not flat_root:
            for rel in (Path("js") / "plugins.js", Path("fonts") / "gamefont.css"):
                src_p = FIXTURE_ROOT / "www" / rel
                if src_p.is_file():
                    zf.writestr(f"www/{rel.as_posix()}", src_p.read_bytes())
    return buf.getvalue()


class _FakeKeyring:
    def __init__(self, *, broken: bool = False) -> None:
        self.broken = broken
        self.store: dict[tuple[str, str], str] = {}

    def set_password(self, service: str, username: str, password: str) -> None:
        if self.broken:
            raise RuntimeError("No keyring backend available")
        self.store[(service, username)] = password

    def get_password(self, service: str, username: str) -> str | None:
        if self.broken:
            raise RuntimeError("No keyring backend available")
        return self.store.get((service, username))

    def delete_password(self, service: str, username: str) -> None:
        if self.broken:
            raise RuntimeError("No keyring backend available")
        self.store.pop((service, username), None)


def _auth_headers(token: str) -> dict[str, str]:
    return {"X-Local-Token": token, "Origin": "http://127.0.0.1:18470"}


@pytest.mark.anyio
async def test_localhost_3_layer_security_host_origin_token_and_csp() -> None:
    app = create_app(port=18470, session_token="tok-secret-123")
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18470") as client:
        # 1. Host header rejection by TrustedHostMiddleware.
        bad_host = await client.get("/", headers={"Host": "evil.example:18470"})
        assert bad_host.status_code == 400

        # 2. Foreign or null Origin rejected even on GET / and APIs.
        bad_origin = await client.get("/", headers={"Origin": "https://attacker.example"})
        assert bad_origin.status_code == 403
        null_origin = await client.post(
            "/api/pick-folder",
            headers={"Origin": "null", "X-Local-Token": "tok-secret-123"},
        )
        assert null_origin.status_code == 403

        # 3. Missing or wrong X-Local-Token rejected on /api/*.
        no_tok = await client.get("/api/credentials")
        assert no_tok.status_code == 403
        wrong_tok = await client.get("/api/credentials", headers={"X-Local-Token": "wrong"})
        assert wrong_tok.status_code == 403

        # 4. Valid GET / injects token JSON-safely with strict CSP and cache headers.
        root_resp = await client.get("/")
        assert root_resp.status_code == 200
        assert '"tok-secret-123"' in root_resp.text
        assert root_resp.headers.get("x-content-type-options") == "nosniff"
        assert root_resp.headers.get("x-frame-options") == "DENY"
        assert root_resp.headers.get("referrer-policy") == "no-referrer"
        assert "no-store" in root_resp.headers.get("cache-control", "")
        assert "default-src 'self'" in root_resp.headers.get("content-security-policy", "")

        # 5. Valid localhost origin + X-Local-Token passes.
        ok = await client.get(
            "/api/credentials",
            headers={"X-Local-Token": "tok-secret-123", "Origin": "http://localhost:18470"},
        )
        assert ok.status_code == 200


def test_find_available_port_falls_back_when_preferred_port_is_busy() -> None:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen(1)
        busy_port = occupied.getsockname()[1]
        chosen = find_available_port("127.0.0.1", preferred=busy_port)
        assert chosen != busy_port
        assert chosen > 0


def test_safe_extract_zip_blocks_zip_slip_symlinks_and_zip_bombs(tmp_path: Path) -> None:
    # 1. Path traversal / zip-slip.
    slip_buf = io.BytesIO()
    with zipfile.ZipFile(slip_buf, "w") as zf:
        zf.writestr("../evil.txt", "pwned")
    with pytest.raises(UnsafeArchiveError):
        safe_extract_zip(slip_buf.getvalue(), tmp_path / "slip")
    assert not (tmp_path / "evil.txt").exists()

    # 2. Absolute / drive-prefixed member.
    drive_buf = io.BytesIO()
    with zipfile.ZipFile(drive_buf, "w") as zf:
        zf.writestr("C:/temp/evil.txt", "pwned")
    with pytest.raises(UnsafeArchiveError):
        safe_extract_zip(drive_buf.getvalue(), tmp_path / "drive")

    # 3. Symlink entry (UNIX mode 0120777).
    sym_buf = io.BytesIO()
    with zipfile.ZipFile(sym_buf, "w") as zf:
        info = zipfile.ZipInfo("link.txt")
        info.create_system = 3
        info.external_attr = (0o120777 << 16) | 0x0
        zf.writestr(info, "/etc/passwd")
    with pytest.raises(UnsafeArchiveError):
        safe_extract_zip(sym_buf.getvalue(), tmp_path / "sym")

    # 4. Decompression cap exceeded.
    bomb_buf = io.BytesIO()
    with zipfile.ZipFile(bomb_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("data/Map001.json", "A" * 4096)
    with pytest.raises(UnsafeArchiveError):
        safe_extract_zip(
            bomb_buf.getvalue(),
            tmp_path / "bomb",
            max_uncompressed_bytes=1024,
        )

    # 5. Flat archive containing raw JSON files normalizes cleanly under dest/data.
    flat_dest = tmp_path / "flat_ok"
    safe_extract_zip(_build_fixture_zip_bytes(flat_root=True), flat_dest)
    profile = inspect_project(flat_dest)
    assert profile.data_dir == flat_dest.resolve() / "data"


def test_credential_store_precedence_headless_fallback_and_log_redaction(tmp_path: Path) -> None:
    fake_kr = _FakeKeyring()
    env = {"GEMINI_API_KEY": "AIzaEnvKey000000000000"}
    store = CredentialStore(keyring_backend=fake_kr, environ=env)

    # Env fallback when session & keyring empty.
    env_key = store.get_key("gemini")
    assert env_key is not None
    assert env_key.get_secret_value() == "AIzaEnvKey000000000000"
    assert store.get_status("gemini").source == "env"

    # Keyring overrides env.
    store.set_key("gemini", "AIzaKeyringSecret111111", persist="keyring")
    kr_key = store.get_key("gemini")
    assert kr_key is not None
    assert kr_key.get_secret_value() == "AIzaKeyringSecret111111"
    assert store.get_status("gemini").source == "keyring"

    # Session overrides keyring.
    store.set_key("gemini", "AIzaSessionSecret222222", persist="session")
    sess_key = store.get_key("gemini")
    assert sess_key is not None
    assert sess_key.get_secret_value() == "AIzaSessionSecret222222"
    assert store.get_status("gemini").source == "session"

    store.delete_key("gemini")
    assert store.get_key("gemini") is not None  # env fallback remains
    assert store.get_status("gemini").source == "env"

    # Headless broken keyring degrades cleanly to session storage.
    headless = CredentialStore(keyring_backend=_FakeKeyring(broken=True), environ={})
    saved_where = headless.set_key("deepseek", "sk-deepseek-secret-999999", persist="keyring")
    assert saved_where == "session"
    assert headless.get_status("deepseek").keyring_available is False
    ds_key = headless.get_key("deepseek")
    assert ds_key is not None
    assert ds_key.get_secret_value() == "sk-deepseek-secret-999999"

    # SecretRedactingFilter scrubs uvicorn.access via AccessFormatter without breaking 5-tuple args.
    from uvicorn.logging import AccessFormatter

    filt = SecretRedactingFilter(secret_getter=store.iter_active_secrets)
    formatter = AccessFormatter(fmt='%(client_addr)s - "%(request_line)s" %(status_code)s')
    rec = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg='%s - "%s %s HTTP/%s" %s',
        args=("127.0.0.1", "GET", "/api/jobs/j1/events?token=tok-session-xyz", "1.1", 200),
        exc_info=None,
    )
    assert filt.filter(rec) is True
    rendered = formatter.format(rec)
    assert "tok-session-xyz" not in rendered
    assert "[REDACTED]" in rendered

    rec2 = logging.LogRecord(
        name="httpx",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg=(
            "Authorization: Bearer custom-openai-key x-goog-api-key=AIzaSuperSecret123456 "
            "sk-or-v1-abcdef123456 x-local-token=customtok?KEY=abc123"
        ),
        args=(),
        exc_info=None,
    )
    filt.filter(rec2)
    msg2 = rec2.getMessage()
    assert "custom-openai-key" not in msg2
    assert "AIzaSuperSecret123456" not in msg2
    assert "sk-or-v1-abcdef123456" not in msg2

    # SecretRedactingFilter formats uvicorn.error color_message so %d / %s
    # placeholders are not printed literally.
    from uvicorn.logging import DefaultFormatter

    err_formatter = DefaultFormatter(fmt="%(levelprefix)s %(message)s", use_colors=True)
    rec_err = logging.LogRecord(
        name="uvicorn.error",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg="Started server process [%d]",
        args=(43210,),
        exc_info=None,
    )
    rec_err.color_message = "Started server process [\x1b[36m%d\x1b[0m]"
    assert filt.filter(rec_err) is True
    rendered_err = err_formatter.format(rec_err)
    assert "43210" in rendered_err
    assert "%d" not in rendered_err

    rec_url = logging.LogRecord(
        name="uvicorn.error",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg="Uvicorn running on %s://%s:%d (Press CTRL+C to quit)",
        args=("http", "127.0.0.1", 18470),
        exc_info=None,
    )
    rec_url.color_message = "Uvicorn running on \x1b[1m%s://%s:%d\x1b[0m (Press CTRL+C to quit)"
    assert filt.filter(rec_url) is True
    rendered_url = err_formatter.format(rec_url)
    assert "http://127.0.0.1:18470" in rendered_url
    assert "%s" not in rendered_url
    assert "%d" not in rendered_url
    assert "customtok" not in msg2
    assert "abc123" not in msg2

    # '.' member inside zip must raise UnsafeArchiveError cleanly.
    dot_buf = io.BytesIO()
    with zipfile.ZipFile(dot_buf, "w") as zf:
        zf.writestr(".", b"x")
    with pytest.raises(UnsafeArchiveError):
        safe_extract_zip(dot_buf.getvalue(), tmp_path / "unused-dest")


def test_favicon_route_serves_ico() -> None:
    from fastapi.testclient import TestClient

    from lokarpg.web.server import create_app

    app = create_app(port=18470, session_token="tok-favicon-test")
    with TestClient(app, base_url="http://127.0.0.1:18470") as client:
        resp = client.get("/favicon.ico")
        assert resp.status_code == 200
        ctype = resp.headers.get("content-type", "")
        assert ctype.startswith(("image/x-icon", "image/vnd.microsoft.icon"))
        assert "max-age=86400" in resp.headers.get("cache-control", "")
        assert resp.content[:4] == b"\x00\x00\x01\x00"


@pytest.mark.anyio
async def test_web_scan_credentials_profile_and_pick_folder(tmp_path: Path) -> None:
    game_root = _copy_fixture_game(tmp_path / "game")
    fake_kr = _FakeKeyring()
    store = CredentialStore(keyring_backend=fake_kr, environ={})

    def ai_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sys_text = body.get("systemInstruction", {}).get("parts", [{}])[0].get("text", "")
        if "localization director" in sys_text:
            payload = {
                "genre_and_tone": "Fantasi Klasik",
                "pronoun_entries": [],
                "glossary_entries": [],
            }
            return httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]},
            )
        return httpx.Response(404)

    picker_results = iter([str(game_root), None])
    app = create_app(
        port=18470,
        session_token="web-tok",
        credential_store=store,
        folder_picker=lambda: next(picker_results),
        transport=httpx.MockTransport(ai_handler),
    )
    headers = _auth_headers("web-tok")

    async with app.router.lifespan_context(app):
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        )
        async with client:
            pick1 = await client.post("/api/pick-folder", headers=headers)
            assert pick1.status_code == 200
            assert pick1.json()["path"] == str(game_root)

            pick2 = await client.post("/api/pick-folder", headers=headers)
            assert pick2.status_code == 200
            assert pick2.json()["path"] is None

            cred_save = await client.post(
                "/api/credentials",
                headers=headers,
                json={
                    "provider": "gemini",
                    "api_key": "AIzaMySecretKey1234567",
                    "persist": "session",
                },
            )
            assert cred_save.status_code == 200
            cred_json = cred_save.json()
            assert cred_json["configured"] is True
            assert cred_json["source"] == "session"
            assert "AIzaMySecretKey1234567" not in cred_save.text

            creds_list = await client.get("/api/credentials", headers=headers)
            assert creds_list.status_code == 200
            assert creds_list.json()["gemini"]["configured"] is True
            assert "AIzaMySecretKey1234567" not in creds_list.text

            # Scan local directory.
            scan_local = await client.post(
                "/api/scan",
                headers=headers,
                json={"project_path": str(game_root), "provider": "gemini"},
            )
            assert scan_local.status_code == 200
            scan_data = scan_local.json()
            assert scan_data["game_title"] == "Chronicles of Silverbrook"
            assert scan_data["translatable_units"] >= 5
            assert scan_data["scan_id"]

            # Scan uploaded data.zip archive.
            zip_bytes = _build_fixture_zip_bytes(flat_root=False)
            scan_zip = await client.post(
                "/api/scan",
                headers=headers,
                files={"file": ("data.zip", zip_bytes, "application/zip")},
                data={"provider": "gemini"},
            )
            assert scan_zip.status_code == 200
            assert scan_zip.json()["game_title"] == "Chronicles of Silverbrook"

            # Profile generation using saved session API key.
            prof_resp = await client.post(
                "/api/profile",
                headers=headers,
                json={"scan_id": scan_data["scan_id"], "provider": "gemini"},
            )
            assert prof_resp.status_code == 200
            assert "Fantasi Klasik" in prof_resp.json()["profile_yaml"]

            # Delete credentials clears key.
            del_resp = await client.delete("/api/credentials/gemini", headers=headers)
            assert del_resp.status_code == 200
            assert del_resp.json()["configured"] is False


@pytest.mark.anyio
async def test_web_jobs_pause_resume_sse_download_and_import_xlsx(tmp_path: Path) -> None:
    game_root = _copy_fixture_game(tmp_path / "game")
    first_request_started = asyncio.Event()
    release_gate = asyncio.Event()
    call_idx = 0

    def slow_free_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        first_request_started.set()
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        return httpx.Response(200, json=[f"ID: {q}" for q in queries])

    class _GatedTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            first_request_started.set()
            await release_gate.wait()
            return slow_free_handler(request)

    jm = JobManager(transport=_GatedTransport(), keepalive_interval=0.05)
    app = create_app(port=18470, session_token="job-tok", job_manager=jm)
    headers = _auth_headers("job-tok")

    async with app.router.lifespan_context(app):
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        )
        async with client:
            scan_resp = await client.post(
                "/api/scan",
                headers=headers,
                json={"project_path": str(game_root)},
            )
            scan_id = scan_resp.json()["scan_id"]

            start_resp = await client.post(
                "/api/jobs",
                headers=headers,
                json={"scan_id": scan_id, "mode": "free", "register": "santai"},
            )
            assert start_resp.status_code == 200
            job_id = start_resp.json()["job_id"]

            await asyncio.wait_for(first_request_started.wait(), timeout=2.0)

            # Pause job after first batch starts, then release transport gate.
            pause_resp = await client.post(f"/api/jobs/{job_id}/pause", headers=headers)
            assert pause_resp.status_code == 200
            release_gate.set()

            # Wait briefly for current chunk to settle into paused state.
            for _ in range(40):
                snap = (await client.get(f"/api/jobs/{job_id}", headers=headers)).json()
                if snap["status"] == "paused":
                    break
                await asyncio.sleep(0.02)
            assert snap["status"] == "paused"

            # Downloading or importing XLSX while active/paused returns 409 Conflict.
            dl_busy = await client.get(f"/api/jobs/{job_id}/download/zip", headers=headers)
            assert dl_busy.status_code == 409

            # Resume and wait until completed.
            resume_resp = await client.post(f"/api/jobs/{job_id}/resume", headers=headers)
            assert resume_resp.status_code == 200
            for _ in range(100):
                snap = (await client.get(f"/api/jobs/{job_id}", headers=headers)).json()
                if snap["status"] == "completed":
                    break
                await asyncio.sleep(0.02)
            assert snap["status"] == "completed"
            assert snap["completed_units"] == snap["total_units"]

            # Disconnecting & reconnecting SSE always delivers immediate snapshot cleanly.
            sse_resp = await client.get(
                f"/api/jobs/{job_id}/events",
                headers=headers,
            )
            assert sse_resp.status_code == 200
            assert "event: snapshot" in sse_resp.text
            assert '"status":"completed"' in sse_resp.text

            # Also verify SSE query token works on /events (for browser EventSource).
            sse_query_resp = await client.get(
                f"/api/jobs/{job_id}/events?token=job-tok",
            )
            assert sse_query_resp.status_code == 200
            assert "event: snapshot" in sse_query_resp.text

            # Download all 5 artifacts including MTool JSON.
            for kind in ("zip", "delta", "xlsx", "report", "mtool"):
                r = await client.get(f"/api/jobs/{job_id}/download/{kind}", headers=headers)
                assert r.status_code == 200
                assert len(r.content) > 0

            dl_zip = await client.get(f"/api/jobs/{job_id}/download/zip", headers=headers)
            with zipfile.ZipFile(io.BytesIO(dl_zip.content), "r") as zf:
                assert "manifest.json" in zf.namelist()
                assert "www/data/Map001.json" in zf.namelist()
                patched_map = json.loads(zf.read("www/data/Map001.json").decode("utf-8"))
                orig_map = read_mv_json(game_root / "www" / "data" / "Map001.json")
                assert verify_structure_invariant(
                    orig_map["events"][1]["pages"][0]["list"],
                    patched_map["events"][1]["pages"][0]["list"],
                ).valid

            # Download XLSX, edit a plain prose row, re-import, and confirm rebuilt ZIP updates.
            dl_xlsx = await client.get(f"/api/jobs/{job_id}/download/xlsx", headers=headers)
            wb = openpyxl.load_workbook(io.BytesIO(dl_xlsx.content))
            ws = wb.active
            assert ws is not None
            row_idx = next(
                r
                for r in range(2, ws.max_row + 1)
                if "\\" not in str(ws.cell(row=r, column=6).value or "")
                and "dungeon" in str(ws.cell(row=r, column=6).value or "").lower()
            )
            ws.cell(row=row_idx, column=7, value="Teks Editor Web UI")
            edited_buf = io.BytesIO()
            wb.save(edited_buf)
            wb.close()

            imp_resp = await client.post(
                f"/api/jobs/{job_id}/import-xlsx",
                headers=headers,
                files={
                    "file": (
                        "review.xlsx",
                        edited_buf.getvalue(),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
            )
            assert imp_resp.status_code == 200
            assert imp_resp.json()["imported_rows"] == 1

            dl_zip_after = await client.get(f"/api/jobs/{job_id}/download/zip", headers=headers)
            with zipfile.ZipFile(io.BytesIO(dl_zip_after.content), "r") as zf:
                common_txt = zf.read("www/data/CommonEvents.json").decode("utf-8")
                assert "Teks Editor Web UI" in common_txt


@pytest.mark.anyio
async def test_web_job_cancel_while_paused_and_sse_keepalive(tmp_path: Path) -> None:
    game_root = _copy_fixture_game(tmp_path / "game")
    first_started = asyncio.Event()
    release_gate = asyncio.Event()

    class _SlowTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            first_started.set()
            await release_gate.wait()
            queries = parse_qs(request.content.decode("utf-8"))["q"]
            return httpx.Response(200, json=[f"ID: {q}" for q in queries])

    jm = JobManager(transport=_SlowTransport(), keepalive_interval=0.05)
    app = create_app(port=18470, session_token="cancel-tok", job_manager=jm)
    headers = _auth_headers("cancel-tok")

    async with app.router.lifespan_context(app):
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        )
        async with client:
            scan_id = (
                await client.post(
                    "/api/scan",
                    headers=headers,
                    json={"project_path": str(game_root)},
                )
            ).json()["scan_id"]
            job_id = (
                await client.post(
                    "/api/jobs",
                    headers=headers,
                    json={"scan_id": scan_id, "mode": "free"},
                )
            ).json()["job_id"]

            await asyncio.wait_for(first_started.wait(), timeout=2.0)

            # Verify live subscriber yields initial snapshot + keepalive, and disconnect
            # leaves background job running cleanly.
            sub_events: list[tuple[str, str]] = []
            async for evt_name, payload in jm.subscribe(job_id):
                sub_events.append((evt_name, payload))
                if evt_name == "keepalive":
                    break
            assert sub_events[0][0] == "snapshot"
            assert any(name == "keepalive" for name, _ in sub_events)
            assert jm.get_snapshot(job_id).status == "running"

            # Cancelling while paused must NOT deadlock; job reaches 'cancelled' cleanly.
            await client.post(f"/api/jobs/{job_id}/pause", headers=headers)
            release_gate.set()
            for _ in range(40):
                st = (await client.get(f"/api/jobs/{job_id}", headers=headers)).json()["status"]
                if st == "paused":
                    break
                await asyncio.sleep(0.02)
            assert st == "paused"

            cancel_resp = await client.post(f"/api/jobs/{job_id}/cancel", headers=headers)
            assert cancel_resp.status_code == 200
            for _ in range(40):
                snap = (await client.get(f"/api/jobs/{job_id}", headers=headers)).json()
                if snap["status"] == "cancelled":
                    break
                await asyncio.sleep(0.02)
            assert snap["status"] == "cancelled"

            cancelled_sse = await client.get(f"/api/jobs/{job_id}/events", headers=headers)
            assert cancelled_sse.status_code == 200
            assert '"status":"cancelled"' in cancelled_sse.text


def test_cli_web_subcommand_invokes_uvicorn_and_loopback_browser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launched: dict[str, Any] = {}

    def fake_uvicorn_run(app: Any, *, host: str, port: int, log_config: Any = None) -> None:
        launched["host"] = host
        launched["port"] = port
        launched["app"] = app
        launched["log_config"] = log_config

    opened_urls: list[str] = []
    monkeypatch.setattr("uvicorn.run", fake_uvicorn_run)
    monkeypatch.setattr("webbrowser.open", lambda url: opened_urls.append(url) or True)

    rc = cli_main(["web", "--host", "127.0.0.1", "--port", "0", "--no-browser"])
    assert rc == 0
    assert launched["host"] == "127.0.0.1"
    assert launched["port"] > 0
    assert "secret_redactor" in launched["log_config"].get("filters", {})
    assert opened_urls == []

    rc2 = cli_main(["web", "--host", "127.0.0.1", "--port", "0"])
    assert rc2 == 0
    assert len(opened_urls) == 1
    assert opened_urls[0].startswith("http://127.0.0.1:")

    # Non-loopback bind and invalid ports are rejected cleanly with exit code 1.
    assert cli_main(["web", "--host", "0.0.0.0", "--no-browser"]) == 1
    assert cli_main(["web", "--port", "70000", "--no-browser"]) == 1


@pytest.mark.anyio
async def test_web_ai_mode_validation_edges_and_sse_token_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lokarpg.translators.ai_client import DEFAULT_RATE_LIMITS_BY_PROVIDER

    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "gemini", (60000, None))
    game_root = _copy_fixture_game(tmp_path / "game")
    store = CredentialStore(keyring_backend=_FakeKeyring(), environ={})
    store.set_key("gemini", "AIzaWebModeSecret12345", persist="session")

    def ai_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sys_text = body.get("systemInstruction", {}).get("parts", [{}])[0].get("text", "")
        if "localization director" in sys_text:
            payload = {
                "genre_and_tone": "Fantasi",
                "pronoun_entries": [],
                "glossary_entries": [],
            }
            return httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]},
            )
        user_text = body["contents"][0]["parts"][0]["text"]
        rows = [json.loads(line) for line in user_text.splitlines() if line.strip().startswith("{")]
        trans = [{"id": r["id"], "text": f"AI: {r['text']}"} for r in rows]
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"text": json.dumps({"translations": trans})}]}}
                ]
            },
        )

    app = create_app(
        port=18470,
        session_token="ai-tok",
        credential_store=store,
        transport=httpx.MockTransport(ai_handler),
        allow_sse_query_token=False,
    )
    headers = _auth_headers("ai-tok")

    async with app.router.lifespan_context(app):
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        )
        async with client:
            # Query tokens rejected on non-events routes and when disabled on /events.
            assert (await client.get("/api/credentials?token=ai-tok")).status_code == 403
            assert (await client.get("/api/jobs/missing")).status_code == 403
            assert (await client.get("/api/jobs/missing", headers=headers)).status_code == 404

            # Bad multipart provider and bad ZIP return clean 400/422, never 500.
            bad_prov = await client.post(
                "/api/scan",
                headers=headers,
                files={"file": ("data.zip", _build_fixture_zip_bytes(), "application/zip")},
                data={"provider": "bogus_provider"},
            )
            assert bad_prov.status_code == 400

            bad_zip = await client.post(
                "/api/scan",
                headers=headers,
                files={"file": ("data.zip", b"not-a-zip", "application/zip")},
            )
            assert bad_zip.status_code == 400

            # Scan valid game and run mode=ai with invalid YAML check first.
            scan_id = (
                await client.post(
                    "/api/scan",
                    headers=headers,
                    json={"project_path": str(game_root), "provider": "gemini"},
                )
            ).json()["scan_id"]

            bad_yaml_job = await client.post(
                "/api/jobs",
                headers=headers,
                json={"scan_id": scan_id, "mode": "ai", "profile_yaml": "version: [invalid"},
            )
            assert bad_yaml_job.status_code == 400

            job_resp = await client.post(
                "/api/jobs",
                headers=headers,
                json={"scan_id": scan_id, "mode": "ai", "provider": "gemini"},
            )
            assert job_resp.status_code == 200
            job_id = job_resp.json()["job_id"]

            for _ in range(100):
                snap = (await client.get(f"/api/jobs/{job_id}", headers=headers)).json()
                if snap["status"] == "completed":
                    break
                await asyncio.sleep(0.02)
            assert snap["status"] == "completed"
            assert snap["artifacts_ready"] is True

            # Terminal job pause/resume returns 409; corrupt XLSX returns 400.
            pause_term = await client.post(f"/api/jobs/{job_id}/pause", headers=headers)
            assert pause_term.status_code == 409
            corrupt_xlsx = await client.post(
                f"/api/jobs/{job_id}/import-xlsx",
                headers=headers,
                files={"file": ("bad.xlsx", b"corrupt", "application/octet-stream")},
            )
            assert corrupt_xlsx.status_code == 400
            assert (await client.get(f"/api/jobs/{job_id}/events?token=ai-tok")).status_code == 403


@pytest.mark.anyio
async def test_web_free_job_waits_cooldown_and_retries_after_rate_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify multi-chunk Free jobs wait out breaker cooldown and retry instead of aborting."""
    import lokarpg.translators.free_google as free_google_mod
    from lokarpg.translators.base import AsyncRateLimiter as RealLimiter
    from lokarpg.translators.base import CircuitBreaker as RealBreaker

    game_root = _copy_fixture_game(tmp_path / "multi_chunk_game")
    map2_commands = [
        cmd
        for i in range(25)
        for cmd in (
            {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
            {"code": 401, "indent": 0, "parameters": [f"Unique dungeon hint line {i}."]},
        )
    ]
    map2_data = {
        "displayName": "Cavern",
        "events": [
            None,
            {"id": 1, "name": "EV001", "pages": [{"list": map2_commands}]},
        ],
    }
    (game_root / "www" / "data" / "Map002.json").write_text(
        json.dumps(map2_data),
        encoding="utf-8",
    )
    mapinfos_path = game_root / "www" / "data" / "MapInfos.json"
    mapinfos = json.loads(mapinfos_path.read_text(encoding="utf-8"))
    mapinfos.append({"id": 2, "name": "Map002", "parentId": 0, "order": 2})
    mapinfos_path.write_text(
        json.dumps(mapinfos),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        free_google_mod,
        "CircuitBreaker",
        lambda **kw: RealBreaker(
            failure_threshold=2,
            cooldown_seconds=0.05,
            jitter_ratio=0.0,
            clock=kw.get("clock", RealBreaker()._clock),
            rng=lambda: 0.0,
        ),
    )
    monkeypatch.setattr(
        free_google_mod,
        "AsyncRateLimiter",
        lambda **kw: RealLimiter(max_concurrency=2, min_delay=0.0, max_delay=0.0),
    )

    clients5_calls = 0

    def transient_429_handler(request: httpx.Request) -> httpx.Response:
        nonlocal clients5_calls
        if "clients5.google.com" in str(request.url):
            clients5_calls += 1
            if clients5_calls <= 2:
                return httpx.Response(429, text="Transient rate limit")
            queries = parse_qs(request.content.decode("utf-8"))["q"]
            return httpx.Response(200, json=[f"Terjemahan: {q}" for q in queries])
        return httpx.Response(429, text="gtx blocked")

    jm = JobManager(transport=httpx.MockTransport(transient_429_handler), keepalive_interval=0.05)
    app = create_app(port=18470, session_token="cool-tok", job_manager=jm)
    headers = _auth_headers("cool-tok")

    async with app.router.lifespan_context(app):
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        )
        async with client:
            scan_id = (
                await client.post(
                    "/api/scan",
                    headers=headers,
                    json={"project_path": str(game_root), "provider": "gemini"},
                )
            ).json()["scan_id"]

            job_id = (
                await client.post(
                    "/api/jobs",
                    headers=headers,
                    json={"scan_id": scan_id, "mode": "free", "register": "santai"},
                )
            ).json()["job_id"]

            snap: dict[str, Any] = {}
            for _ in range(150):
                snap = (await client.get(f"/api/jobs/{job_id}", headers=headers)).json()
                if snap["status"] in ("completed", "failed", "cancelled"):
                    break
                await asyncio.sleep(0.02)

            assert snap["status"] == "completed"
            assert snap["quarantined_units"] == 0
            assert snap["translated_units"] == snap["total_units"]
            assert snap["retries"] >= 1


def test_windows_dpi_awareness_helper_priority_and_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ctypes
    import sys
    from types import SimpleNamespace

    from lokarpg.web.server import _enable_windows_dpi_awareness

    # Non-Windows host must exit cleanly without touching ctypes.windll.
    monkeypatch.setattr(sys, "platform", "linux")
    _enable_windows_dpi_awareness()

    # Primary Per-Monitor v2 context API (-4) succeeds -> shcore/legacy DPI APIs skipped.
    calls: list[tuple[str, Any]] = []

    def ctx_ok(val: Any) -> int:
        calls.append(("ctx", getattr(val, "value", val)))
        return 1

    fake_user32 = SimpleNamespace(
        SetProcessDpiAwarenessContext=ctx_ok,
        SetProcessDPIAware=lambda: calls.append(("legacy", None)) or 1,
    )
    fake_shcore = SimpleNamespace(
        SetProcessDpiAwareness=lambda level: calls.append(("shcore", level)) or 0
    )
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        ctypes,
        "windll",
        SimpleNamespace(user32=fake_user32, shcore=fake_shcore),
        raising=False,
    )
    _enable_windows_dpi_awareness()
    assert fake_user32.SetProcessDpiAwarenessContext.argtypes == [ctypes.c_void_p]
    assert calls == [("ctx", ctypes.c_void_p(-4).value)]

    # Fallback chain: ctx fails -> shcore fails -> legacy SetProcessDPIAware runs safely.
    calls.clear()

    def ctx_fail(_val: Any) -> int:
        calls.append(("ctx_fail", None))
        return 0

    def shcore_fail(_level: int) -> int:
        calls.append(("shcore_fail", None))
        raise OSError("not supported")

    fake_user32_fb = SimpleNamespace(
        SetProcessDpiAwarenessContext=ctx_fail,
        SetProcessDPIAware=lambda: calls.append(("legacy", None)) or 1,
    )
    fake_shcore_fb = SimpleNamespace(SetProcessDpiAwareness=shcore_fail)
    monkeypatch.setattr(
        ctypes,
        "windll",
        SimpleNamespace(user32=fake_user32_fb, shcore=fake_shcore_fb),
        raising=False,
    )
    _enable_windows_dpi_awareness()
    assert calls == [("ctx_fail", None), ("shcore_fail", None), ("legacy", None)]


@pytest.mark.anyio
async def test_path_injection_guards_and_workflow_permissions(tmp_path: Path) -> None:
    import yaml

    from lokarpg.core.models import NotMVProjectError
    from lokarpg.web.security import validate_local_mv_project_path

    # 1. Helper accepts unpacked MV folders with spaces (both parent and www/) cleanly.
    spaced_parent = _copy_fixture_game(tmp_path / "Tes game")
    assert validate_local_mv_project_path(str(spaced_parent)) == spaced_parent.resolve()
    assert (
        validate_local_mv_project_path(str(spaced_parent / "www"))
        == (spaced_parent / "www").resolve()
    )

    # 2. Traversal, null-byte, empty, missing, and non-MV directories must raise ValueError/NotMV.
    with pytest.raises(ValueError):
        validate_local_mv_project_path("")
    with pytest.raises(ValueError):
        validate_local_mv_project_path(f"{spaced_parent}\x00evil")
    with pytest.raises(ValueError):
        validate_local_mv_project_path(f"{spaced_parent}/../{spaced_parent.name}")

    non_mv_dir = tmp_path / "plain_dir"
    non_mv_dir.mkdir()
    with pytest.raises((ValueError, NotMVProjectError)):
        validate_local_mv_project_path(str(non_mv_dir))

    # 3. HTTP routes reject traversal/null bytes while serving allowlisted static & spaced MV paths.
    app = create_app(port=18470, session_token="sec-path-tok")
    headers = _auth_headers("sec-path-tok")
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
        ok_scan = await client.post(
            "/api/scan",
            headers=headers,
            json={"project_path": str(spaced_parent / "www"), "provider": "gemini"},
        )
        assert ok_scan.status_code == 200

        for bad_path in (
            f"{spaced_parent}/../{spaced_parent.name}",
            f"{spaced_parent}\x00bad",
            str(non_mv_dir),
        ):
            bad_scan = await client.post(
                "/api/scan",
                headers=headers,
                json={"project_path": bad_path, "provider": "gemini"},
            )
            assert bad_scan.status_code == 400

        assert (await client.get("/static/app.js")).status_code == 200
        for bad_static in (
            "/static/..%2F..%2Fpyproject.toml",
            "/static/..%5C..%5Cpyproject.toml",
            "/static/app.js%00.txt",
        ):
            assert (await client.get(bad_static)).status_code == 404

    # 4. CI and PyPI publish workflows declare explicit least-privilege permissions.
    repo_root = Path(__file__).resolve().parent.parent
    ci_wf = yaml.safe_load((repo_root / ".github" / "workflows" / "ci.yml").read_text("utf-8"))
    assert ci_wf.get("permissions") == {"contents": "read"}

    pub_wf = yaml.safe_load(
        (repo_root / ".github" / "workflows" / "publish.yml").read_text("utf-8")
    )
    assert pub_wf.get("permissions") == {"contents": "read"}
    assert pub_wf["jobs"]["pypi-publish"].get("permissions") == {
        "id-token": "write",
        "contents": "read",
    }
