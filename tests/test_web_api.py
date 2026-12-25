from __future__ import annotations

import asyncio
import io
import json
import logging
import zipfile
from pathlib import Path
from typing import Any, Self
from urllib.parse import parse_qs

import httpx
import openpyxl
import pytest
from conftest import async_wait_until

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


def test_secret_redacting_filter_scrubs_exc_stack_and_url_encoded() -> None:
    import urllib.parse

    short_secret = "sk-overlap-1234"
    long_secret = "sk-overlap-1234-longer"
    encoded_secret = urllib.parse.quote(long_secret, safe="")
    filt = SecretRedactingFilter(secret_getter=lambda: [short_secret, long_secret])

    # Delegates to sanitize_error_text: longest-first + URL-encoded secret redaction.
    rec_url_enc = logging.LogRecord(
        name="app.http",
        level=logging.ERROR,
        pathname="",
        lineno=0,
        msg=f"raw={long_secret} enc={encoded_secret}",
        args=(),
        exc_info=None,
    )
    assert filt.filter(rec_url_enc) is True
    assert long_secret not in rec_url_enc.getMessage()
    assert short_secret not in rec_url_enc.getMessage()
    assert encoded_secret not in rec_url_enc.getMessage()
    assert rec_url_enc.getMessage() == "raw=[REDACTED] enc=[REDACTED]"

    # Scrubs exc_info, exc_text, and stack_info on standard records and clears raw exc_info.
    try:
        raise RuntimeError(f"boom {long_secret}")
    except RuntimeError:
        import sys

        exc_info = sys.exc_info()
    rec_exc = logging.LogRecord(
        name="app.worker",
        level=logging.ERROR,
        pathname="",
        lineno=0,
        msg="failed",
        args=(),
        exc_info=exc_info,
        sinfo=f"stack trace with {short_secret}",
    )
    rec_exc.exc_text = f"cached exc {long_secret}"
    assert filt.filter(rec_exc) is True
    assert rec_exc.exc_info is None
    assert rec_exc.exc_text is not None and long_secret not in rec_exc.exc_text
    assert "[REDACTED]" in rec_exc.exc_text
    assert rec_exc.stack_info is not None and short_secret not in rec_exc.stack_info

    # Scrubs exc_info/stack_info on uvicorn.access early-return path while keeping 5-tuple args.
    rec_access = logging.LogRecord(
        name="uvicorn.access",
        level=logging.ERROR,
        pathname="",
        lineno=0,
        msg='%s - "%s %s HTTP/%s" %s',
        args=("127.0.0.1", "GET", f"/api/x?token={encoded_secret}", "1.1", 500),
        exc_info=exc_info,
        sinfo=f"access stack {long_secret}",
    )
    assert filt.filter(rec_access) is True
    assert isinstance(rec_access.args, tuple) and len(rec_access.args) == 5
    assert encoded_secret not in rec_access.args[2]
    assert rec_access.exc_info is None
    assert rec_access.exc_text is not None and long_secret not in rec_access.exc_text
    assert rec_access.stack_info is not None and long_secret not in rec_access.stack_info

    # Clean exception without secrets keeps exc_info intact.
    try:
        raise ValueError("harmless error")
    except ValueError:
        import sys

        clean_exc_info = sys.exc_info()
    rec_clean = logging.LogRecord(
        name="app.ok",
        level=logging.ERROR,
        pathname="",
        lineno=0,
        msg="clean",
        args=(),
        exc_info=clean_exc_info,
    )
    assert filt.filter(rec_clean) is True
    assert rec_clean.exc_info is clean_exc_info


def test_favicon_route_serves_ico() -> None:
    from lokarpg.web.server import create_app

    async def _run() -> None:
        app = create_app(port=18470, session_token="tok-favicon-test")
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:18470",
            ) as client,
        ):
            resp = await client.get("/favicon.ico")
        assert resp.status_code == 200
        ctype = resp.headers.get("content-type", "")
        assert ctype.startswith(("image/x-icon", "image/vnd.microsoft.icon"))
        assert "max-age=86400" in resp.headers.get("cache-control", "")
        assert resp.content[:4] == b"\x00\x00\x01\x00"

    asyncio.run(_run())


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
            async def _poll_paused() -> dict[str, Any] | None:
                cur = (await client.get(f"/api/jobs/{job_id}", headers=headers)).json()
                return cur if cur["status"] == "paused" else None

            snap = await async_wait_until(
                _poll_paused,
                timeout=10.0,
                interval=0.02,
                message="Job did not pause after POST /pause",
            )
            assert snap["status"] == "paused"

            # Downloading or importing XLSX while active/paused returns 409 Conflict.
            dl_busy = await client.get(f"/api/jobs/{job_id}/download/zip", headers=headers)
            assert dl_busy.status_code == 409

            # Resume and wait until completed.
            resume_resp = await client.post(f"/api/jobs/{job_id}/resume", headers=headers)
            assert resume_resp.status_code == 200

            async def _poll_completed() -> dict[str, Any] | None:
                cur = (await client.get(f"/api/jobs/{job_id}", headers=headers)).json()
                return cur if cur["status"] == "completed" else None

            snap = await async_wait_until(
                _poll_completed,
                timeout=10.0,
                interval=0.02,
                message="Resumed job did not complete",
            )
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

            # SSE query token authentication is disabled by default; require X-Local-Token header.
            sse_query_resp = await client.get(
                f"/api/jobs/{job_id}/events?token=job-tok",
            )
            assert sse_query_resp.status_code == 403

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

            async def _poll_paused_status() -> str | None:
                cur = (await client.get(f"/api/jobs/{job_id}", headers=headers)).json()["status"]
                return str(cur) if cur == "paused" else None

            st = await async_wait_until(
                _poll_paused_status,
                timeout=10.0,
                interval=0.02,
                message="Job did not pause before cancel",
            )
            assert st == "paused"

            cancel_resp = await client.post(f"/api/jobs/{job_id}/cancel", headers=headers)
            assert cancel_resp.status_code == 200

            async def _poll_cancelled() -> dict[str, Any] | None:
                cur = (await client.get(f"/api/jobs/{job_id}", headers=headers)).json()
                return cur if cur["status"] == "cancelled" else None

            snap = await async_wait_until(
                _poll_cancelled,
                timeout=10.0,
                interval=0.02,
                message="Paused job did not cancel",
            )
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

    class _DummyConn:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

    monkeypatch.setattr("uvicorn.run", fake_uvicorn_run)
    monkeypatch.setattr("socket.create_connection", lambda *_args, **_kw: _DummyConn())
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
        items_block = user_text.split("TARGET ITEMS TO TRANSLATE:\n", 1)[-1]
        rows = [
            json.loads(line) for line in items_block.splitlines() if line.strip().startswith("{")
        ]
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

            async def _poll_ai_completed() -> dict[str, Any] | None:
                cur = (await client.get(f"/api/jobs/{job_id}", headers=headers)).json()
                return cur if cur["status"] == "completed" else None

            snap = await async_wait_until(
                _poll_ai_completed,
                timeout=10.0,
                interval=0.02,
                message="AI job did not complete",
            )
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
        if request.url.host == "clients5.google.com":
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

            async def _poll_free_terminal() -> dict[str, Any] | None:
                cur = (await client.get(f"/api/jobs/{job_id}", headers=headers)).json()
                if cur["status"] in ("completed", "failed", "cancelled"):
                    return cur
                return None

            snap = await async_wait_until(
                _poll_free_terminal,
                timeout=10.0,
                interval=0.02,
                message="Retry free job did not reach terminal status",
            )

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


@pytest.mark.anyio
async def test_web_job_post_translation_phases_never_show_100_early_and_fail_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import lokarpg.web.job_manager as jm_mod

    game_root = _copy_fixture_game(tmp_path / "phase_game")

    def free_handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        return httpx.Response(200, json=[f"Terjemahan: {q}" for q in queries])

    jm = JobManager(transport=httpx.MockTransport(free_handler), keepalive_interval=0.05)
    try:
        summary = await jm.register_scan(project_path=game_root)

        # Record every broadcast snapshot in exact chronological order.
        observed: list[tuple[str, str, str, int | None]] = []
        orig_broadcast = jm._broadcast

        def spy_broadcast(job: Any, event_name: str, snapshot: Any) -> None:
            observed.append(
                (snapshot.status, snapshot.phase, snapshot.phase_detail, snapshot.progress_percent)
            )
            orig_broadcast(job, event_name, snapshot)

        monkeypatch.setattr(jm, "_broadcast", spy_broadcast)

        snap = await jm.start_job(scan_id=summary.scan_id, mode="free", register="santai")
        job = jm._get_job(snap.job_id)
        assert job.task is not None
        await asyncio.wait_for(job.task, timeout=10.0)

        final_snap = jm.get_snapshot(snap.job_id)
        assert final_snap.status == "completed"
        assert final_snap.progress_percent == 100
        assert final_snap.artifacts_ready is True

        # No running snapshot may report 100%, and build phases must appear before completed.
        running_pcts = [
            pct for status, _, _, pct in observed if status == "running" and pct is not None
        ]
        assert running_pcts
        assert all(pct < 100 for pct in running_pcts)
        seen_phases = [phase for _, phase, _, _ in observed if phase]
        assert "layout" in seen_phases
        assert "qa" in seen_phases
        assert "packaging" in seen_phases
        assert "exporting" in seen_phases
        assert seen_phases[-1] == "completed"

        # Force a failure during packaging AND a secondary DB status update error.
        def boom_zip(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("Simulated disk full during ZIP build")

        monkeypatch.setattr(jm_mod, "build_patch_zip", boom_zip)
        snap_fail = await jm.start_job(scan_id=summary.scan_id, mode="free", register="santai")
        fail_job = jm._get_job(snap_fail.job_id)
        assert fail_job.task is not None
        await asyncio.wait_for(fail_job.task, timeout=10.0)

        failed_snap = jm.get_snapshot(snap_fail.job_id)
        assert failed_snap.status == "failed"
        assert failed_snap.error is not None
        assert "Simulated disk full" in failed_snap.error
        assert failed_snap.artifacts_ready is False
    finally:
        await jm.shutdown()


def test_run_qa_scales_linearly_with_many_protected_terms(tmp_path: Path) -> None:
    import time

    from lokarpg.core.models import (
        DatabaseTerms,
        FontInfo,
        LogicScanReport,
        ParsedProject,
        PluginFlags,
        ProjectProfile,
        TextUnit,
    )
    from lokarpg.core.qa import run_qa

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    many_terms = frozenset(f"Arcane Item Term {i}" for i in range(1000)) | {"Aldric"}
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=data_dir,
        game_title="ScaleTest",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(protected_terms=many_terms),
    )
    units = tuple(
        TextUnit(
            unit_id=f"u{i}",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text=f"Aldric found Arcane Item Term {i % 100} inside the dungeon room {i}!",
            speaker="Aldric",
            location=f"Map001:ev1:p0.list[{i}]",
        )
        for i in range(500)
    )
    translations = {
        u.unit_id: (
            f"Aldric menemukan Arcane Item Term {idx % 100} di dalam ruang bawah tanah {idx}!"
        )
        for idx, u in enumerate(units)
    }
    parsed = ParsedProject(profile=profile, logic_scan=LogicScanReport(), units=units)

    t0 = time.perf_counter()
    report = run_qa(parsed, translations, force_no_lingua=True)
    elapsed = time.perf_counter() - t0
    assert report.total_checked == 500
    assert elapsed < 3.0, f"run_qa regressed to {elapsed:.2f}s for 500 units x 1000 terms"


@pytest.mark.anyio
async def test_post_jobs_non_blocking_preparing_phase_and_failure_transition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    import lokarpg.web.job_manager as jm_mod

    game_root = _copy_fixture_game(tmp_path / "prep_game")

    def free_handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        return httpx.Response(200, json=[f"Terjemahan: {q}" for q in queries])

    jm = JobManager(transport=httpx.MockTransport(free_handler), keepalive_interval=0.05)
    app = create_app(port=18470, session_token="prep-tok", job_manager=jm)
    headers = _auth_headers("prep-tok")

    observed_phases: list[str] = []
    orig_broadcast = jm._broadcast

    def spy_broadcast(job: Any, event_name: str, snapshot: Any) -> None:
        if snapshot.phase and (not observed_phases or observed_phases[-1] != snapshot.phase):
            observed_phases.append(snapshot.phase)
        orig_broadcast(job, event_name, snapshot)

    monkeypatch.setattr(jm, "_broadcast", spy_broadcast)

    prep_entered = threading.Event()
    prep_release = threading.Event()
    real_cache_cls = jm_mod.TranslationCache

    def gated_cache(*args: Any, **kwargs: Any) -> Any:
        prep_entered.set()
        prep_release.wait(timeout=5.0)
        return real_cache_cls(*args, **kwargs)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
        scan_resp = await client.post(
            "/api/scan",
            headers=headers,
            json={"project_path": str(game_root)},
        )
        assert scan_resp.status_code == 200
        scan_id = scan_resp.json()["scan_id"]

        # Force background item extraction + cache init to be gated; POST /api/jobs must not block.
        ws = jm._get_workspace(scan_id)
        orig_extract = jm_mod.translation_items_from_parsed

        extract_entered = threading.Event()
        extract_release = threading.Event()

        def slow_extract(parsed_proj: Any, *args: Any, **kwargs: Any) -> Any:
            extract_entered.set()
            extract_release.wait(timeout=10.0)
            return orig_extract(parsed_proj, *args, **kwargs)

        ws.items = ()
        monkeypatch.setattr(jm_mod, "translation_items_from_parsed", slow_extract)
        monkeypatch.setattr(jm_mod, "TranslationCache", gated_cache)

        try:
            start_resp = await client.post(
                "/api/jobs",
                headers=headers,
                json={"scan_id": scan_id, "mode": "free", "register": "santai"},
            )

            assert start_resp.status_code == 200
            initial_snap = start_resp.json()
            job_id = initial_snap["job_id"]
            assert initial_snap["phase"] == "preparing"
            assert "Menyiapkan file game" in initial_snap["phase_detail"]

            await async_wait_until(
                extract_entered.is_set,
                timeout=10.0,
                interval=0.01,
                message="Background extract did not start",
            )
            assert extract_entered.is_set()
            assert not extract_release.is_set()
        finally:
            extract_release.set()

        await async_wait_until(
            prep_entered.is_set,
            timeout=10.0,
            interval=0.01,
            message="Background prep did not start",
        )
        assert prep_entered.is_set()

        mid_snap = (await client.get(f"/api/jobs/{job_id}", headers=headers)).json()
        assert mid_snap["phase"] == "preparing"
        prep_release.set()

        managed_job = jm._get_job(job_id)
        assert managed_job.worker_thread is not None
        assert managed_job.worker_thread.daemon is True
        assert managed_job.task is not None
        await asyncio.wait_for(managed_job.task, timeout=10.0)

        done_snap = (await client.get(f"/api/jobs/{job_id}", headers=headers)).json()
        assert done_snap["status"] == "completed"
        for expected_phase in (
            "preparing",
            "translating",
            "layout",
            "qa",
            "packaging",
            "exporting",
            "completed",
        ):
            assert expected_phase in observed_phases, observed_phases

        # Error during `preparing` must transition status cleanly to `failed` with sanitized detail.
        def failing_cache(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("Simulated cache open failure during preparing")

        monkeypatch.setattr(jm_mod, "translation_items_from_parsed", orig_extract)
        monkeypatch.setattr(jm_mod, "TranslationCache", failing_cache)

        fail_start = await client.post(
            "/api/jobs",
            headers=headers,
            json={"scan_id": scan_id, "mode": "free", "register": "santai"},
        )
        assert fail_start.status_code == 200
        fail_init = fail_start.json()
        assert fail_init["phase"] == "preparing"
        fail_job = jm._get_job(fail_init["job_id"])
        assert fail_job.task is not None
        await asyncio.wait_for(fail_job.task, timeout=5.0)

        fail_snap = (await client.get(f"/api/jobs/{fail_init['job_id']}", headers=headers)).json()
        assert fail_snap["status"] == "failed"
        assert fail_snap["phase"] == "failed"
        assert fail_snap["error"] is not None
        assert "Simulated cache open failure during preparing" in fail_snap["error"]


@pytest.mark.anyio
async def test_sse_generator_and_daemon_worker_close_cleanly_on_shutdown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time
    from collections.abc import AsyncIterator

    game_root = _copy_fixture_game(tmp_path / "shutdown_game")
    transport_started = asyncio.Event()
    transport_release = asyncio.Event()

    class _BlockedTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            transport_started.set()
            await transport_release.wait()
            queries = parse_qs(request.content.decode("utf-8"))["q"]
            return httpx.Response(200, json=[f"ID: {q}" for q in queries])

    # Long keepalive_interval proves shutdown event breaks SSE immediately without waiting 30s.
    jm = JobManager(transport=_BlockedTransport(), keepalive_interval=30.0)
    try:
        snapshot_sent = asyncio.Event()
        orig_subscribe = jm.subscribe

        async def _signaling_subscribe(sub_job_id: str) -> AsyncIterator[tuple[str, str]]:
            async for event_name, payload in orig_subscribe(sub_job_id):
                yield event_name, payload
                if event_name == "snapshot":
                    # Resumes after server.py receives and emits the initial snapshot event.
                    snapshot_sent.set()

        monkeypatch.setattr(jm, "subscribe", _signaling_subscribe)
        app = create_app(
            port=18470,
            session_token="shut-tok",
            job_manager=jm,
            keepalive_interval=30.0,
        )
        headers = _auth_headers("shut-tok")

        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:18470",
            ) as client,
        ):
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

            await asyncio.wait_for(transport_started.wait(), timeout=5.0)
            managed = jm._get_job(job_id)
            assert managed.worker_thread is not None
            assert managed.worker_thread.daemon is True

            sse_task = asyncio.create_task(
                client.get(f"/api/jobs/{job_id}/events", headers=headers)
            )
            await asyncio.wait_for(snapshot_sent.wait(), timeout=5.0)
            assert len(managed.subscribers) == 1

            t0 = time.perf_counter()
            jm.request_shutdown()
            sse_resp = await asyncio.wait_for(sse_task, timeout=2.0)
            assert (time.perf_counter() - t0) < 2.0
            assert sse_resp.status_code == 200
            assert "event: snapshot" in sse_resp.text
            assert len(managed.subscribers) == 0
    finally:
        transport_release.set()
        await jm.shutdown()


@pytest.mark.anyio
async def test_web_estimate_hybrid_and_hybrid_job_routing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lokarpg.core.cache import TranslationCache
    from lokarpg.translators.ai_client import DEFAULT_RATE_LIMITS_BY_PROVIDER
    from lokarpg.web.job_manager import _chunk_translation_items

    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "gemini", (60000, None))
    game_root = _copy_fixture_game(tmp_path / "hybrid_web_game")
    store = CredentialStore(keyring_backend=_FakeKeyring(), environ={})
    store.set_key("gemini", "AIzaHybridWebSecret12345", persist="session")

    seen = {"free_calls": 0, "ai_calls": 0, "profiler_calls": 0}

    def hybrid_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host in {"clients5.google.com", "translate.googleapis.com"}:
            seen["free_calls"] += 1
            queries = parse_qs(request.content.decode("utf-8"))["q"]
            return httpx.Response(200, json=[f"Gratis: {q}" for q in queries])
        body = json.loads(request.content.decode("utf-8"))
        sys_text = body.get("systemInstruction", {}).get("parts", [{}])[0].get("text", "")
        if "localization director" in sys_text:
            seen["profiler_calls"] += 1
            payload = {
                "genre_and_tone": "Fantasi",
                "pronoun_entries": [],
                "glossary_entries": [],
            }
            return httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]},
            )
        seen["ai_calls"] += 1
        user_text = body["contents"][0]["parts"][0]["text"]
        items_block = user_text.split("TARGET ITEMS TO TRANSLATE:\n", 1)[-1]
        rows = [
            json.loads(line) for line in items_block.splitlines() if line.strip().startswith("{")
        ]
        trans = [{"id": r["id"], "text": f"AI: {r['text']}"} for r in rows]
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"text": json.dumps({"translations": trans})}]}}
                ]
            },
        )

    jm = JobManager(
        credential_store=store,
        transport=httpx.MockTransport(hybrid_handler),
        keepalive_interval=0.05,
    )
    app = create_app(
        port=18470,
        session_token="hybrid-tok",
        credential_store=store,
        job_manager=jm,
    )
    headers = _auth_headers("hybrid-tok")

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
        scan_id = (
            await client.post(
                "/api/scan",
                headers=headers,
                json={"project_path": str(game_root), "provider": "gemini"},
            )
        ).json()["scan_id"]

        est_ai = (
            await client.post(
                "/api/estimate",
                headers=headers,
                json={"scan_id": scan_id, "mode": "ai", "provider": "gemini"},
            )
        ).json()
        est_hybrid = (
            await client.post(
                "/api/estimate",
                headers=headers,
                json={"scan_id": scan_id, "mode": "hybrid", "provider": "gemini"},
            )
        ).json()
        assert est_hybrid["mode"] == "hybrid"
        assert est_hybrid["ai_units"] > 0
        assert est_hybrid["free_units"] > 0
        assert est_hybrid["ai_units"] < est_ai["ai_units"]

        ws = jm._get_workspace(scan_id)
        assert len(_chunk_translation_items(list(ws.items), max_chunk_items=60)) == 1

        start_resp = await client.post(
            "/api/jobs",
            headers=headers,
            json={"scan_id": scan_id, "mode": "hybrid", "provider": "gemini", "register": "santai"},
        )
        assert start_resp.status_code == 200
        job_id = start_resp.json()["job_id"]
        job = jm._get_job(job_id)
        assert job.task is not None
        await asyncio.wait_for(job.task, timeout=10.0)

        snap = (await client.get(f"/api/jobs/{job_id}", headers=headers)).json()
        assert snap["status"] == "completed"
        assert snap["mode"] == "hybrid"
        assert snap["ai_units"] == est_hybrid["ai_units"]
        assert snap["free_units"] == est_hybrid["free_units"]
        assert snap["artifacts_ready"] is True
        assert seen["free_calls"] >= 1
        assert seen["ai_calls"] >= 1
        assert seen["profiler_calls"] == 1

        with TranslationCache(ws.db_path) as cache:
            job_rec = cache.get_job(job_id)
            assert job_rec is not None
            assert job_rec.mode == "hybrid"
            cfg = json.loads(job_rec.config_json)
            assert cfg["mode"] == "hybrid"
            assert cfg["free_register"] == "santai"
            prog = cache.list_job_progress(job_id)
            entries = cache.get_translations_batch([r.cache_key for r in prog])
            modes_seen = {e.mode for e in entries.values()}
            assert "free_html" in modes_seen
            assert "ai_cerdas" in modes_seen


@pytest.mark.anyio
async def test_web_job_pauses_on_402_401_rpd_syncs_partial_progress_and_cross_mode_resumes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lokarpg.core.cache import TranslationCache
    from lokarpg.translators.ai_client import DEFAULT_RATE_LIMITS_BY_PROVIDER

    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "gemini", (60000, None))
    game_root = _copy_fixture_game(tmp_path / "pause_resume_game")
    store = CredentialStore(keyring_backend=_FakeKeyring(), environ={})
    store.set_key("gemini", "AIzaPauseResumeKey12345", persist="session")

    state = {"ai_mode": "402"}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host in {"clients5.google.com", "translate.googleapis.com"}:
            queries = parse_qs(request.content.decode("utf-8"))["q"]
            return httpx.Response(200, json=[f"Gratis: {q}" for q in queries])
        body = json.loads(request.content.decode("utf-8"))
        sys_text = body.get("systemInstruction", {}).get("parts", [{}])[0].get("text", "")
        if "localization director" in sys_text:
            if state["ai_mode"] == "401_profiler":
                return httpx.Response(401, json={"error": {"message": "Invalid API key"}})
            payload = {
                "genre_and_tone": "Fantasi",
                "pronoun_entries": [],
                "glossary_entries": [],
            }
            return httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]},
            )
        if state["ai_mode"] == "402":
            return httpx.Response(402, json={"error": {"message": "Payment required"}})
        if state["ai_mode"] == "rpd":
            return httpx.Response(
                429,
                json={
                    "error": {
                        "message": "Quota exceeded for quota metric 'Requests per day'",
                        "details": [
                            {
                                "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                                "violations": [{"quotaId": "GenerateRequestsPerDayPerProject"}],
                            }
                        ],
                    }
                },
            )
        user_text = body["contents"][0]["parts"][0]["text"]
        items_block = user_text.split("TARGET ITEMS TO TRANSLATE:\n", 1)[-1]
        rows = [
            json.loads(line) for line in items_block.splitlines() if line.strip().startswith("{")
        ]
        trans = [{"id": r["id"], "text": f"AI: {r['text']}"} for r in rows]
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"text": json.dumps({"translations": trans})}]}}
                ]
            },
        )

    jm = JobManager(
        credential_store=store,
        transport=httpx.MockTransport(handler),
        keepalive_interval=0.05,
    )
    app = create_app(
        port=18470,
        session_token="pr-tok",
        credential_store=store,
        job_manager=jm,
    )
    headers = _auth_headers("pr-tok")

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
        scan_id = (
            await client.post(
                "/api/scan",
                headers=headers,
                json={"project_path": str(game_root), "provider": "gemini"},
            )
        ).json()["scan_id"]

        # Hybrid job hits 402 on AI subbatch after Free subbatch succeeds -> PAUSED + partial sync.
        job_id = (
            await client.post(
                "/api/jobs",
                headers=headers,
                json={
                    "scan_id": scan_id,
                    "mode": "hybrid",
                    "provider": "gemini",
                    "register": "santai",
                },
            )
        ).json()["job_id"]

        async def _poll_status(target_job_id: str, expected: str) -> dict[str, Any] | None:
            cur = (await client.get(f"/api/jobs/{target_job_id}", headers=headers)).json()
            return cur if cur["status"] == expected else None

        snap = await async_wait_until(
            lambda: _poll_status(job_id, "paused"),
            timeout=10.0,
            interval=0.02,
            message="Hybrid job did not pause on payment_required",
        )
        assert snap["status"] == "paused"
        assert snap["pause_reason"] == "payment_required"
        assert snap["completed_units"] > 0
        assert snap["translated_units"] > 0
        assert snap["error"]

        # Switching to unconfigured AI provider raises 400 and preserves paused state/error.
        bad_resume = await client.post(
            f"/api/jobs/{job_id}/resume",
            headers=headers,
            json={"mode": "ai", "provider": "deepseek"},
        )
        assert bad_resume.status_code == 400
        still_paused = (await client.get(f"/api/jobs/{job_id}", headers=headers)).json()
        assert still_paused["status"] == "paused"
        assert still_paused["pause_reason"] == "payment_required"

        ws = jm._get_workspace(scan_id)
        with TranslationCache(ws.db_path) as cache:
            pre_keys = {
                r.unit_id: r.cache_key
                for r in cache.list_job_progress(job_id)
                if r.status == "translated"
            }
            assert pre_keys

        # Cross-Mode Resume to Free finishes remaining units without altering pre_keys.
        resume_free = await client.post(
            f"/api/jobs/{job_id}/resume",
            headers=headers,
            json={"mode": "free", "register": "santai"},
        )
        assert resume_free.status_code == 200
        job = jm._get_job(job_id)
        assert job.task is not None
        await asyncio.wait_for(job.task, timeout=10.0)
        done_snap = (await client.get(f"/api/jobs/{job_id}", headers=headers)).json()
        assert done_snap["status"] == "completed"
        assert done_snap["mode"] == "free"
        assert done_snap["artifacts_ready"] is True

        with TranslationCache(ws.db_path) as cache:
            post_map = cache.get_unit_progress_map(job_id)
            for uid, k in pre_keys.items():
                assert post_map[uid].cache_key == k

        # 401 during Stage 1 Profiler pauses cleanly and resumes with empty body.
        ws.style_profile_path.unlink(missing_ok=True)
        state["ai_mode"] = "401_profiler"
        job401_id = (
            await client.post(
                "/api/jobs",
                headers=headers,
                json={"scan_id": scan_id, "mode": "ai", "provider": "gemini"},
            )
        ).json()["job_id"]
        snap401 = await async_wait_until(
            lambda: _poll_status(job401_id, "paused"),
            timeout=10.0,
            interval=0.02,
            message="Profiler 401 job did not pause",
        )
        assert snap401["status"] == "paused"
        assert snap401["pause_reason"] == "auth_error"

        store.set_key("gemini", "AIzaFixedKey67890", persist="session")
        state["ai_mode"] = "ok"
        res401 = await client.post(f"/api/jobs/{job401_id}/resume", headers=headers)
        assert res401.status_code == 200
        job401 = jm._get_job(job401_id)
        assert job401.task is not None
        await asyncio.wait_for(job401.task, timeout=10.0)
        assert (await client.get(f"/api/jobs/{job401_id}", headers=headers)).json()[
            "status"
        ] == "completed"

        # 3. RPD exhaustion sets pause_reason='quota_rpd' (use uncached model preset).
        state["ai_mode"] = "rpd"
        job_rpd_id = (
            await client.post(
                "/api/jobs",
                headers=headers,
                json={
                    "scan_id": scan_id,
                    "mode": "ai",
                    "provider": "gemini",
                    "model": "gemini-3.6-flash",
                },
            )
        ).json()["job_id"]
        snap_rpd = await async_wait_until(
            lambda: _poll_status(job_rpd_id, "paused"),
            timeout=10.0,
            interval=0.02,
            message="RPD job did not pause",
        )
        assert snap_rpd["status"] == "paused"
        assert snap_rpd["pause_reason"] == "quota_rpd"
        await client.post(f"/api/jobs/{job_rpd_id}/cancel", headers=headers)
        job_rpd = jm._get_job(job_rpd_id)
        assert job_rpd.task is not None
        await asyncio.wait_for(job_rpd.task, timeout=5.0)


@pytest.mark.anyio
async def test_hotfix_d3_web_job_manager_passes_glossary_keep_terms_to_free_translator(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hotfix D3: JobManager passes glossary_keep_terms & glossary_hash to FreeGoogle."""
    import lokarpg.web.job_manager as jm_mod
    from lokarpg.translators.ai_client import DEFAULT_RATE_LIMITS_BY_PROVIDER
    from lokarpg.translators.free_google import FreeGoogleTranslator as RealFreeTranslator

    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "gemini", (60000, None))
    game_root = _copy_fixture_game(tmp_path / "d3_glossary_parity_game")
    store = CredentialStore(keyring_backend=_FakeKeyring(), environ={})
    store.set_key("gemini", "AIzaD3ParityKey12345", persist="session")

    captured_kwargs: list[dict[str, Any]] = []

    def _spy_free_translator(*args: Any, **kwargs: Any) -> RealFreeTranslator:
        captured_kwargs.append(dict(kwargs))
        return RealFreeTranslator(*args, **kwargs)

    monkeypatch.setattr(jm_mod, "FreeGoogleTranslator", _spy_free_translator)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host in {"clients5.google.com", "translate.googleapis.com"}:
            queries = parse_qs(request.content.decode("utf-8"))["q"]
            return httpx.Response(200, json=[f"Gratis: {q}" for q in queries])
        body = json.loads(request.content.decode("utf-8"))
        sys_text = body.get("systemInstruction", {}).get("parts", [{}])[0].get("text", "")
        if "localization director" in sys_text:
            payload = {
                "genre_and_tone": "Fantasi",
                "pronoun_entries": [],
                "glossary_entries": [
                    {"term": "Zephyria", "mode": "keep", "target": "", "category": "Locations"},
                    {"term": "star", "mode": "keep", "target": "", "category": "Items"},
                ],
            }
            return httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]},
            )
        user_text = body["contents"][0]["parts"][0]["text"]
        items_block = user_text.split("TARGET ITEMS TO TRANSLATE:\n", 1)[-1]
        rows = [
            json.loads(line) for line in items_block.splitlines() if line.strip().startswith("{")
        ]
        trans = [{"id": r["id"], "text": f"AI: {r['text']}"} for r in rows]
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"text": json.dumps({"translations": trans})}]}}
                ]
            },
        )

    jm = JobManager(
        credential_store=store,
        transport=httpx.MockTransport(handler),
        keepalive_interval=0.05,
    )
    app = create_app(
        port=18470,
        session_token="d3-tok",
        credential_store=store,
        job_manager=jm,
    )
    headers = _auth_headers("d3-tok")

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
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
                json={
                    "scan_id": scan_id,
                    "mode": "hybrid",
                    "provider": "gemini",
                    "register": "santai",
                },
            )
        ).json()["job_id"]
        job = jm._get_job(job_id)
        assert job.task is not None
        await asyncio.wait_for(job.task, timeout=10.0)

    assert captured_kwargs
    kw = captured_kwargs[0]
    keep_terms = kw.get("glossary_keep_terms")
    assert keep_terms is not None
    assert "Zephyria" in keep_terms
    assert "star" not in keep_terms
    assert kw.get("glossary_hash") not in (None, "", "none")


@pytest.mark.anyio
async def test_web_cancel_and_pause_responsiveness_mid_flight(tmp_path: Path) -> None:
    import time

    game_root = _copy_fixture_game(tmp_path / "cancel_fast_game")
    started = asyncio.Event()
    never_released = asyncio.Event()

    class _HangingTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            started.set()
            await never_released.wait()
            return httpx.Response(200, json=[])

    jm = JobManager(transport=_HangingTransport(), keepalive_interval=0.05)
    app = create_app(port=18470, session_token="fast-cancel-tok", job_manager=jm)
    headers = _auth_headers("fast-cancel-tok")

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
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

        await asyncio.wait_for(started.wait(), timeout=2.0)

        pause_resp = await client.post(f"/api/jobs/{job_id}/pause", headers=headers)
        assert pause_resp.status_code == 200
        pause_json = pause_resp.json()
        assert pause_json["status"] == "running"
        assert "jeda" in pause_json["phase_detail"].lower()

        t0 = time.perf_counter()
        cancel_resp = await client.post(f"/api/jobs/{job_id}/cancel", headers=headers)
        assert cancel_resp.status_code == 200
        assert "membatalkan" in cancel_resp.json()["phase_detail"].lower()

        job = jm._get_job(job_id)
        assert job.task is not None
        await asyncio.wait_for(job.task, timeout=2.0)
        elapsed = time.perf_counter() - t0
        assert elapsed < 2.0
        assert jm.get_snapshot(job_id).status == "cancelled"


@pytest.mark.anyio
async def test_api_estimate_returns_rpd_fields_for_free_and_paid_tiers(tmp_path: Path) -> None:
    game_root = _copy_fixture_game(tmp_path / "est_rpd_game")
    jm = JobManager(keepalive_interval=0.05)
    app = create_app(port=18470, session_token="est-rpd-tok", job_manager=jm)
    headers = _auth_headers("est-rpd-tok")

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
        scan_id = (
            await client.post(
                "/api/scan",
                headers=headers,
                json={"project_path": str(game_root), "provider": "gemini"},
            )
        ).json()["scan_id"]

        est_free = (
            await client.post(
                "/api/estimate",
                headers=headers,
                json={
                    "scan_id": scan_id,
                    "mode": "ai",
                    "provider": "gemini",
                    "model": "gemini-3.5-flash-lite",
                    "billing_tier": "free",
                },
            )
        ).json()
        assert est_free["estimated_requests"] >= 2
        assert est_free["rpd_limit"] == 500

        est_flash = (
            await client.post(
                "/api/estimate",
                headers=headers,
                json={
                    "scan_id": scan_id,
                    "mode": "ai",
                    "provider": "gemini",
                    "model": "gemini-3.8-flash",
                    "billing_tier": "free",
                },
            )
        ).json()
        assert est_flash["estimated_requests"] >= 2
        assert est_flash["rpd_limit"] == 20

        est_paid = (
            await client.post(
                "/api/estimate",
                headers=headers,
                json={
                    "scan_id": scan_id,
                    "mode": "ai",
                    "provider": "gemini",
                    "model": "gemini-3.5-flash-lite",
                    "billing_tier": "paid",
                },
            )
        ).json()
        assert est_paid["estimated_requests"] == est_free["estimated_requests"]
        assert est_paid["rpd_limit"] is None


@pytest.mark.anyio
async def test_job_manager_hybrid_free_syncs_stage1_tier1_register_and_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hybrid Free receives derived register & style_profile produced by Stage 1 Auto-Profiler."""
    import lokarpg.web.job_manager as jm_mod
    from lokarpg.translators.ai_client import DEFAULT_RATE_LIMITS_BY_PROVIDER
    from lokarpg.translators.free_google import FreeGoogleTranslator as RealFreeTranslator

    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "gemini", (60000, None))
    game_root = _copy_fixture_game(tmp_path / "hybrid_stage1_sync_game")
    store = CredentialStore(keyring_backend=_FakeKeyring(), environ={})
    store.set_key("gemini", "AIzaStage1SyncKey12345", persist="session")

    captured_kwargs: list[dict[str, Any]] = []

    def _spy_free_translator(*args: Any, **kwargs: Any) -> RealFreeTranslator:
        captured_kwargs.append(dict(kwargs))
        return RealFreeTranslator(*args, **kwargs)

    monkeypatch.setattr(jm_mod, "FreeGoogleTranslator", _spy_free_translator)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host in {"clients5.google.com", "translate.googleapis.com"}:
            queries = parse_qs(request.content.decode("utf-8"))["q"]
            return httpx.Response(200, json=[f"Gratis: {q}" for q in queries])
        body = json.loads(request.content.decode("utf-8"))
        sys_text = body.get("systemInstruction", {}).get("parts", [{}])[0].get("text", "")
        if "localization director" in sys_text:
            payload = {
                "genre_and_tone": "Formal royal chronicle",
                "default_casualness_tier": "tier_1_sopan_santai",
                "pronoun_entries": [
                    {
                        "speaker_id": "NARRATOR",
                        "self_pronoun": "saya",
                        "other_pronoun": "Anda",
                        "tone": "sopan",
                        "casualness_tier": "tier_1_sopan_santai",
                    }
                ],
                "glossary_entries": [],
            }
            return httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]},
            )
        user_text = body["contents"][0]["parts"][0]["text"]
        items_block = user_text.split("TARGET ITEMS TO TRANSLATE:\n", 1)[-1]
        rows = [
            json.loads(line) for line in items_block.splitlines() if line.strip().startswith("{")
        ]
        trans = [{"id": r["id"], "text": f"AI: {r['text']}"} for r in rows]
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"text": json.dumps({"translations": trans})}]}}
                ]
            },
        )

    jm = JobManager(
        credential_store=store,
        transport=httpx.MockTransport(handler),
        keepalive_interval=0.05,
    )
    app = create_app(
        port=18470,
        session_token="sync-tok",
        credential_store=store,
        job_manager=jm,
    )
    headers = _auth_headers("sync-tok")

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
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
                json={
                    "scan_id": scan_id,
                    "mode": "hybrid",
                    "provider": "gemini",
                },
            )
        ).json()["job_id"]
        job = jm._get_job(job_id)
        assert job.task is not None
        await asyncio.wait_for(job.task, timeout=10.0)

    assert captured_kwargs
    kw = captured_kwargs[0]
    assert kw.get("style_profile") is not None
    assert kw["style_profile"].default_casualness_tier == "tier_1_sopan_santai"
    assert kw["post_editor"].default_register == "netral"


@pytest.mark.anyio
async def test_web_custom_rules_templates_validation_and_job_wiring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import lokarpg.web.job_manager as jm_mod
    from lokarpg.core.custom_rules import (
        STARTER_GLOSSARY_YAML,
        STARTER_QA_RULES_YAML,
        compute_free_rules_hash,
        parse_custom_glossary_text,
        parse_custom_qa_rules_text,
    )
    from lokarpg.translators.ai_client import DEFAULT_RATE_LIMITS_BY_PROVIDER
    from lokarpg.translators.ai_translator import AITranslator
    from lokarpg.translators.free_google import FreeGoogleTranslator
    from lokarpg.web.security import MAX_RULES_YAML_BYTES

    assert MAX_RULES_YAML_BYTES == 512 * 1024
    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "gemini", (60000, None))
    game_root = _copy_fixture_game(tmp_path / "custom_rules_game")
    store = CredentialStore(keyring_backend=_FakeKeyring(), environ={})
    store.set_key("gemini", "AIzaCustomRulesTest12345", persist="session")

    profiler_called = 0
    captured_free_kwargs: list[dict[str, Any]] = []
    captured_ai_kwargs: list[dict[str, Any]] = []
    captured_qa_kwargs: list[dict[str, Any]] = []

    orig_free_init = FreeGoogleTranslator.__init__
    orig_ai_init = AITranslator.__init__
    orig_run_qa = jm_mod.run_qa

    def spy_free_init(self: FreeGoogleTranslator, *args: Any, **kwargs: Any) -> None:
        captured_free_kwargs.append(dict(kwargs))
        orig_free_init(self, *args, **kwargs)

    def spy_ai_init(self: AITranslator, *args: Any, **kwargs: Any) -> None:
        captured_ai_kwargs.append(dict(kwargs))
        orig_ai_init(self, *args, **kwargs)

    def spy_run_qa(*args: Any, **kwargs: Any) -> Any:
        captured_qa_kwargs.append(dict(kwargs))
        return orig_run_qa(*args, **kwargs)

    monkeypatch.setattr(FreeGoogleTranslator, "__init__", spy_free_init)
    monkeypatch.setattr(AITranslator, "__init__", spy_ai_init)
    monkeypatch.setattr(jm_mod, "run_qa", spy_run_qa)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal profiler_called
        if request.url.host == "clients5.google.com":
            queries = parse_qs(request.content.decode("utf-8"))["q"]
            return httpx.Response(200, json=[f"Gratis: {q}" for q in queries])
        body = json.loads(request.content.decode("utf-8"))
        sys_text = body.get("systemInstruction", {}).get("parts", [{}])[0].get("text", "")
        if "localization director" in sys_text:
            profiler_called += 1
            prof_payload = {
                "genre_and_tone": "Fantasy RPG",
                "default_casualness_tier": "tier_2_santai_natural",
                "pronoun_entries": [],
                "glossary_entries": [],
            }
            return httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": json.dumps(prof_payload)}]}}]},
            )
        user_text = body["contents"][0]["parts"][0]["text"]
        items_block = user_text.split("TARGET ITEMS TO TRANSLATE:\n", 1)[-1]
        rows = [
            json.loads(line) for line in items_block.splitlines() if line.strip().startswith("{")
        ]
        trans = [{"id": r["id"], "text": f"AI: {r['text']}"} for r in rows]
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"text": json.dumps({"translations": trans})}]}}
                ]
            },
        )

    jm = JobManager(
        credential_store=store,
        transport=httpx.MockTransport(handler),
        keepalive_interval=0.05,
    )
    app = create_app(
        port=18470,
        session_token="cr-tok-123",
        credential_store=store,
        job_manager=jm,
    )
    headers = _auth_headers("cr-tok-123")

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
        # 1. GET /api/templates/{kind}
        tpl_g = await client.get("/api/templates/glossary", headers=headers)
        assert tpl_g.status_code == 200
        assert "text/yaml" in tpl_g.headers["content-type"]
        assert "glossary_starter.yaml" in tpl_g.headers.get("content-disposition", "")
        parsed_g = parse_custom_glossary_text(tpl_g.text)
        assert parsed_g == parse_custom_glossary_text(STARTER_GLOSSARY_YAML)

        tpl_q = await client.get("/api/templates/qa_rules", headers=headers)
        assert tpl_q.status_code == 200
        assert "text/yaml" in tpl_q.headers["content-type"]
        assert "qa_rules_starter.yaml" in tpl_q.headers.get("content-disposition", "")
        parsed_q = parse_custom_qa_rules_text(tpl_q.text)
        assert parsed_q == parse_custom_qa_rules_text(STARTER_QA_RULES_YAML)

        # 2. POST /api/custom-rules/validate (valid, invalid regex/YAML, oversize > 512 KB)
        val_g = await client.post(
            "/api/custom-rules/validate",
            headers=headers,
            json={"kind": "glossary", "content": STARTER_GLOSSARY_YAML},
        )
        assert val_g.status_code == 200
        assert val_g.json() == {"valid": True, "summary": {"terms": len(parsed_g)}}

        val_q = await client.post(
            "/api/custom-rules/validate",
            headers=headers,
            json={"kind": "qa_rules", "content": STARTER_QA_RULES_YAML},
        )
        assert val_q.status_code == 200
        assert val_q.json() == {
            "valid": True,
            "summary": {
                "avoid": len(parsed_q.prompt_avoid_words),
                "replacements": len(parsed_q.replacements),
                "forbidden": len(parsed_q.qa_forbidden_words),
            },
        }

        bad_q = await client.post(
            "/api/custom-rules/validate",
            headers=headers,
            json={"kind": "qa_rules", "content": "qa_forbidden_words:\n  - '[unclosed'\n"},
        )
        assert bad_q.status_code == 400
        assert "detail" in bad_q.json()

        oversize = await client.post(
            "/api/custom-rules/validate",
            headers=headers,
            json={"kind": "glossary", "content": "a: b\n" * 150_000},
        )
        assert oversize.status_code in (400, 413)

        # 3. Start hybrid job with custom_glossary_yaml & custom_qa_rules_yaml WITHOUT profile_yaml.
        scan_id = (
            await client.post(
                "/api/scan",
                headers=headers,
                json={"project_path": str(game_root), "provider": "gemini"},
            )
        ).json()["scan_id"]

        custom_glossary_yaml = "Silverbrook: Perakjernih\n"
        custom_qa_yaml = (
            "prompt_avoid_words:\n"
            "  - bahwasanya\n"
            "replacements:\n"
            "  - pattern: 'tidak perlu takut'\n"
            "    replacement: 'tenang saja'\n"
            "qa_forbidden_words:\n"
            "  - '\\bbahwasanya\\b'\n"
        )
        job_resp = await client.post(
            "/api/jobs",
            headers=headers,
            json={
                "scan_id": scan_id,
                "mode": "hybrid",
                "provider": "gemini",
                "custom_glossary_yaml": custom_glossary_yaml,
                "custom_qa_rules_yaml": custom_qa_yaml,
            },
        )
        assert job_resp.status_code == 200
        job_id = job_resp.json()["job_id"]
        job = jm._get_job(job_id)
        assert job.task is not None
        await asyncio.wait_for(job.task, timeout=10.0)

        # Stage 1 Auto-Profiler MUST still run when profile_yaml is omitted!
        assert profiler_called == 1
        assert job.style_profile is not None
        assert job.style_profile.glossary["Silverbrook"].target == "Perakjernih"
        assert "bahwasanya" in job.style_profile.prompt_avoid_words

        # Downstream wiring: PostEditor, FreeGoogleTranslator glossary_hash, AITranslator, run_qa.
        assert captured_free_kwargs
        free_kw = captured_free_kwargs[0]
        expected_rules = parse_custom_qa_rules_text(custom_qa_yaml)
        assert free_kw["glossary_hash"] == compute_free_rules_hash(
            job.style_profile, expected_rules
        )
        assert (
            free_kw["post_editor"].postedit("tidak perlu takut", bucket="DIALOGUE") == "tenang saja"
        )

        assert captured_ai_kwargs
        assert captured_ai_kwargs[0]["custom_qa_rules"] == expected_rules

        assert captured_qa_kwargs
        assert captured_qa_kwargs[0]["extra_forbidden_words"] == expected_rules.qa_forbidden_words

        # Persisted on disk in .rpgmv_id/, and empty string clears persisted files.
        work_dir = game_root / ".rpgmv_id"
        assert (work_dir / "custom_glossary.yaml").is_file()
        assert (work_dir / "custom_qa_rules.yaml").is_file()

        clear_resp = await client.post(
            "/api/jobs",
            headers=headers,
            json={
                "scan_id": scan_id,
                "mode": "free",
                "custom_glossary_yaml": "",
                "custom_qa_rules_yaml": "",
            },
        )
        assert clear_resp.status_code == 200
        clear_job = jm._get_job(clear_resp.json()["job_id"])
        assert clear_job.task is not None
        await asyncio.wait_for(clear_job.task, timeout=10.0)

    assert not (work_dir / "custom_glossary.yaml").exists()
    assert not (work_dir / "custom_qa_rules.yaml").exists()


@pytest.mark.anyio
async def test_web_download_collapsed_review_xlsx_and_import_invalidation(
    tmp_path: Path,
) -> None:
    game_root = _copy_fixture_game(tmp_path / "collapsed_xlsx_game")
    map_path = game_root / "www" / "data" / "Map001.json"
    map_data = json.loads(map_path.read_text(encoding="utf-8"))
    dup_events: list[dict[str, Any] | None] = [None]
    for ev_id in (1, 2, 3):
        dup_events.append(
            {
                "id": ev_id,
                "name": f"EV{ev_id:03d}",
                "pages": [
                    {
                        "list": [
                            {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                            {
                                "code": 401,
                                "indent": 0,
                                "parameters": ["Welcome to Silverbrook!"],
                            },
                            {"code": 0, "indent": 0, "parameters": []},
                        ]
                    }
                ],
            }
        )
    map_data["events"] = dup_events
    map_path.write_text(json.dumps(map_data), encoding="utf-8")

    def free_handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        return httpx.Response(200, json=[f"ID:{q}" for q in queries])

    jm = JobManager(transport=httpx.MockTransport(free_handler), keepalive_interval=0.05)
    app = create_app(port=18470, session_token="col-tok", job_manager=jm)
    headers = _auth_headers("col-tok")

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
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
                json={"scan_id": scan_id, "mode": "free", "register": "santai"},
            )
        ).json()["job_id"]

        job = jm._get_job(job_id)
        assert job.task is not None
        await asyncio.wait_for(job.task, timeout=10.0)

        # Default download (collapsed=False) preserves standard non-collapsed schema.
        normal_resp = await client.get(f"/api/jobs/{job_id}/download/xlsx", headers=headers)
        assert normal_resp.status_code == 200
        wb_norm = openpyxl.load_workbook(io.BytesIO(normal_resp.content))
        ws_norm = wb_norm["Review"]
        norm_headers = [
            ws_norm.cell(row=1, column=c).value for c in range(1, ws_norm.max_column + 1)
        ]
        assert "unit_ids" not in norm_headers
        dup_norm_rows = [
            r
            for r in range(2, ws_norm.max_row + 1)
            if ws_norm.cell(row=r, column=6).value == "Welcome to Silverbrook!"
        ]
        assert len(dup_norm_rows) == 3
        wb_norm.close()

        # Collapsed download groups identical rows with occurrence_count & ';'-joined unit_ids.
        col_resp = await client.get(
            f"/api/jobs/{job_id}/download/xlsx?collapsed=true", headers=headers
        )
        assert col_resp.status_code == 200
        wb_col = openpyxl.load_workbook(io.BytesIO(col_resp.content))
        ws_col = wb_col["Review"]
        col_headers = [ws_col.cell(row=1, column=c).value for c in range(1, ws_col.max_column + 1)]
        assert "occurrence_count" in col_headers
        assert "unit_ids" in col_headers
        occ_col = col_headers.index("occurrence_count") + 1
        uids_col = col_headers.index("unit_ids") + 1
        dup_col_rows = [
            r
            for r in range(2, ws_col.max_row + 1)
            if ws_col.cell(row=r, column=6).value == "Welcome to Silverbrook!"
        ]
        assert len(dup_col_rows) == 1
        row_idx = dup_col_rows[0]
        assert str(ws_col.cell(row=row_idx, column=occ_col).value) == "3"
        joined_ids = str(ws_col.cell(row=row_idx, column=uids_col).value or "")
        assert len(joined_ids.split(";")) == 3

        # Edit collapsed row, import, and re-download collapsed=true -> reflects updated edit.
        ws_col.cell(row=row_idx, column=7, value="Selamat datang di Silverbrook!")
        edited_buf = io.BytesIO()
        wb_col.save(edited_buf)
        wb_col.close()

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
        assert imp_resp.json()["imported_rows"] == 3

        col_after = await client.get(
            f"/api/jobs/{job_id}/download/xlsx?collapsed=true", headers=headers
        )
        assert col_after.status_code == 200
        wb_after = openpyxl.load_workbook(io.BytesIO(col_after.content))
        ws_after = wb_after["Review"]
        after_vals = [
            ws_after.cell(row=r, column=7).value
            for r in range(2, ws_after.max_row + 1)
            if ws_after.cell(row=r, column=6).value == "Welcome to Silverbrook!"
        ]
        wb_after.close()
        assert after_vals == ["Selamat datang di Silverbrook!"]


def test_credential_store_multi_key_pool_keyring_compat_masking_and_cap() -> None:
    from lokarpg.web.security import KEYRING_SERVICE_NAME

    fake_kr = _FakeKeyring()
    # Pre-seed legacy plain string format in keyring.
    fake_kr.set_password(KEYRING_SERVICE_NAME, "gemini", "AIzaLegacyPlain123456")
    store = CredentialStore(keyring_backend=fake_kr, environ={})

    legacy_key = store.get_key("gemini")
    assert legacy_key is not None
    assert legacy_key.get_secret_value() == "AIzaLegacyPlain123456"
    assert [k.get_secret_value() for k in store.get_keys("gemini")] == ["AIzaLegacyPlain123456"]

    st1 = store.get_status("gemini")
    assert st1.configured is True
    assert st1.key_count == 1
    assert len(st1.masked_keys) == 1
    assert st1.masked_keys[0].id == "kr-legacy-gemini"
    assert st1.masked_keys[0].masked_preview == "AIza...3456"
    assert "AIzaLegacyPlain123456" not in st1.model_dump_json()
    legacy_by_id = store.get_key_by_id("gemini", "kr-legacy-gemini")
    assert legacy_by_id is not None
    assert legacy_by_id.get_secret_value() == "AIzaLegacyPlain123456"

    # Add second key to pool and verify keyring persistence across reload.
    added = store.add_key("gemini", "AIzaBackupPoolKey9876", persist=True, label="Cadangan 1")
    assert added.masked_preview == "AIza...9876"
    reloaded = CredentialStore(keyring_backend=fake_kr, environ={})
    assert [k.get_secret_value() for k in reloaded.get_keys("gemini")] == [
        "AIzaLegacyPlain123456",
        "AIzaBackupPoolKey9876",
    ]
    st2 = reloaded.get_status("gemini")
    assert st2.key_count == 2
    assert "AIzaLegacyPlain123456" not in st2.model_dump_json()
    assert "AIzaBackupPoolKey9876" not in st2.model_dump_json()

    filt = SecretRedactingFilter(secret_getter=reloaded.iter_active_secrets)
    rec = logging.LogRecord(
        "x", logging.INFO, "", 0, "k1=AIzaLegacyPlain123456 k2=AIzaBackupPoolKey9876", (), None
    )
    filt.filter(rec)
    msg = rec.getMessage()
    assert "AIzaLegacyPlain123456" not in msg
    assert "AIzaBackupPoolKey9876" not in msg

    # Remove first key by id -> leaves only second key.
    reloaded.remove_key("gemini", st2.masked_keys[0].id)
    assert [k.get_secret_value() for k in reloaded.get_keys("gemini")] == ["AIzaBackupPoolKey9876"]

    # Cap at 10 keys per provider.
    for idx in range(2, 11):
        reloaded.add_key("gemini", f"AIzaCapKeyNumber{idx:04d}", persist="session")
    assert reloaded.get_status("gemini").key_count == 10
    with pytest.raises(ValueError):
        reloaded.add_key("gemini", "AIzaCapKeyOverflow11", persist="session")


@pytest.mark.anyio
async def test_web_api_credential_test_pool_endpoints_and_stage12_pool_sharing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lokarpg.translators.ai_client import DEFAULT_RATE_LIMITS_BY_PROVIDER

    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "gemini", (60000, None))
    game_root = _copy_fixture_game(tmp_path / "pool_api_game")
    fake_kr = _FakeKeyring()
    store = CredentialStore(keyring_backend=fake_kr, environ={})

    stage_keys_seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models") and request.method == "GET":
            k = request.headers.get("x-goog-api-key", "")
            if k == "AIzaTestGoodKey123456":
                return httpx.Response(200, json={"models": []})
            return httpx.Response(401, json={"error": {"message": f"Invalid {k}"}})
        body = json.loads(request.content.decode("utf-8"))
        k = request.headers.get("x-goog-api-key", "")
        sys_txt = body.get("systemInstruction", {}).get("parts", [{}])[0].get("text", "")
        stage = "profiler" if "localization director" in sys_txt else "translator"
        stage_keys_seen.append((stage, k))
        if k == "AIzaStage1DeadKey0001":
            return httpx.Response(401, json={"error": {"message": "Revoked key"}})
        if stage == "profiler":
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
        items_block = user_text.split("TARGET ITEMS TO TRANSLATE:\n", 1)[-1]
        rows = [
            json.loads(line) for line in items_block.splitlines() if line.strip().startswith("{")
        ]
        trans = [{"id": r["id"], "text": f"ID: {r['text']}"} for r in rows]
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"text": json.dumps({"translations": trans})}]}}
                ]
            },
        )

    jm = JobManager(credential_store=store, transport=httpx.MockTransport(handler))
    app = create_app(
        port=18470,
        session_token="pool-tok",
        credential_store=store,
        job_manager=jm,
        transport=httpx.MockTransport(handler),
    )
    headers = _auth_headers("pool-tok")

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
        # 1. Test unsaved key directly.
        t_good = await client.post(
            "/api/credentials/test",
            headers=headers,
            json={"provider": "gemini", "api_key": "AIzaTestGoodKey123456"},
        )
        assert t_good.status_code == 200
        assert t_good.json()["valid"] is True
        assert "AIzaTestGoodKey123456" not in t_good.text

        t_bad = await client.post(
            "/api/credentials/test",
            headers=headers,
            json={"provider": "gemini", "api_key": "AIzaBadSecretKey99999"},
        )
        assert t_bad.status_code == 200
        assert t_bad.json()["valid"] is False
        assert "AIzaBadSecretKey99999" not in t_bad.text

        # 2. Add two keys to pool & test stored key by key_id without raw key in request/response.
        add1 = await client.post(
            "/api/credentials/gemini/keys",
            headers=headers,
            json={"api_key": "AIzaStage1DeadKey0001", "persist": "keyring", "label": "Utama"},
        )
        assert add1.status_code == 200
        assert add1.json()["key_count"] == 1
        assert "AIzaStage1DeadKey0001" not in add1.text

        add2 = await client.post(
            "/api/credentials/gemini/keys",
            headers=headers,
            json={"api_key": "AIzaTestGoodKey123456", "persist": "keyring", "label": "Cadangan"},
        )
        assert add2.status_code == 200
        st = add2.json()
        assert st["key_count"] == 2
        assert len(st["masked_keys"]) == 2
        assert "AIzaTestGoodKey123456" not in add2.text

        key2_id = st["masked_keys"][1]["id"]
        t_stored = await client.post(
            "/api/credentials/test",
            headers=headers,
            json={"provider": "gemini", "key_id": key2_id},
        )
        assert t_stored.status_code == 200
        assert t_stored.json()["valid"] is True
        assert "AIzaTestGoodKey123456" not in t_stored.text

        # 3. Run job: key1 dies with 401 in Stage 1 -> rotates to key2 -> Stage 2 skips key1!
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
                json={"scan_id": scan_id, "mode": "ai", "provider": "gemini"},
            )
        ).json()["job_id"]
        job = jm._get_job(job_id)
        assert job.task is not None
        await asyncio.wait_for(job.task, timeout=10.0)
        assert jm.get_snapshot(job_id).status == "completed"
        translator_keys = [k for stg, k in stage_keys_seen if stg == "translator"]
        assert translator_keys and all(k == "AIzaTestGoodKey123456" for k in translator_keys)

        # 4. Delete key #1 by key_id -> leaves key #2.
        key1_id = st["masked_keys"][0]["id"]
        del_one = await client.delete(f"/api/credentials/gemini/keys/{key1_id}", headers=headers)
        assert del_one.status_code == 200
        assert del_one.json()["key_count"] == 1
        assert del_one.json()["masked_keys"][0]["id"] == key2_id


@pytest.mark.anyio
async def test_web_api_multi_provider_fallback_stage2_stage1_and_exhausted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lokarpg.core.builder import resolve_cached_translations
    from lokarpg.core.cache import TranslationCache
    from lokarpg.core.models import GameStyleProfile
    from lokarpg.engines.rm_json.inspector import inspect_project
    from lokarpg.engines.rm_json.parser import extract_project
    from lokarpg.translators.ai_client import DEFAULT_RATE_LIMITS_BY_PROVIDER

    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "gemini", (60000, None))
    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "groq", (60000, None))
    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "deepseek", (60000, None))

    game_root = _copy_fixture_game(tmp_path / "fallback_game")
    map_path = game_root / "www" / "data" / "Map001.json"
    map_data = json.loads(map_path.read_text(encoding="utf-8"))
    events_list: list[dict[str, Any] | None] = [None]
    for ev_id in range(1, 5):
        events_list.append(
            {
                "id": ev_id,
                "name": f"EV{ev_id:03d}",
                "pages": [
                    {
                        "list": [
                            {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                            {
                                "code": 401,
                                "indent": 0,
                                "parameters": [f"Fallback dialogue line {ev_id} in Silverbrook."],
                            },
                            {"code": 0, "indent": 0, "parameters": []},
                        ]
                    }
                ],
            }
        )
    map_data["events"] = events_list
    map_path.write_text(json.dumps(map_data), encoding="utf-8")

    store = CredentialStore(keyring_backend=_FakeKeyring(), environ={})
    store.set_key("gemini", "AIzaFbGeminiKey111111", persist="session")
    store.set_key("groq", "gsk_FbGroqKey22222222", persist="session")
    store.set_key("deepseek", "sk-fb-deepseek-333333", persist="session")

    mode = {"scenario": "stage2_rpd", "gemini_calls": 0, "profiler_calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        body = json.loads(request.content.decode("utf-8"))
        if host == "generativelanguage.googleapis.com":
            sys_txt = body.get("systemInstruction", {}).get("parts", [{}])[0].get("text", "")
            if "localization director" in sys_txt:
                mode["profiler_calls"] += 1
                if mode["scenario"] == "stage1_402":
                    return httpx.Response(402, json={"error": {"message": "No credits"}})
                payload = {
                    "genre_and_tone": "Fantasi",
                    "pronoun_entries": [],
                    "glossary_entries": [],
                }
                return httpx.Response(
                    200,
                    json={"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]},
                )
            if mode["scenario"] == "all_exhausted":
                return httpx.Response(402, json={"error": {"message": "Gemini out of credits"}})
            mode["gemini_calls"] += 1
            return httpx.Response(
                429,
                json={"error": {"message": "Requests per day limit reached"}},
            )

        # OpenAI-compatible (Groq / DeepSeek)
        msgs = body.get("messages", [])
        sys_txt = msgs[0]["content"] if msgs else ""
        if "localization director" in sys_txt:
            mode["profiler_calls"] += 1
            payload = {
                "genre_and_tone": "Fantasi",
                "pronoun_entries": [],
                "glossary_entries": [],
            }
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"finish_reason": "stop", "message": {"content": json.dumps(payload)}}
                    ]
                },
            )
        if mode["scenario"] == "all_exhausted":
            return httpx.Response(
                429,
                json={"error": {"message": "Daily limit exceeded"}},
            )
        user_txt = msgs[-1]["content"]
        items_block = user_txt.split("TARGET ITEMS TO TRANSLATE:\n", 1)[-1]
        rows = [
            json.loads(line) for line in items_block.splitlines() if line.strip().startswith("{")
        ]
        lines = "\n".join(json.dumps({"id": r["id"], "text": f"{host}: {r['text']}"}) for r in rows)
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": lines}}]},
        )

    jm = JobManager(credential_store=store, transport=httpx.MockTransport(handler))
    app = create_app(
        port=18470,
        session_token="fb-tok",
        credential_store=store,
        job_manager=jm,
    )
    headers = _auth_headers("fb-tok")

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
        scan_id = (
            await client.post(
                "/api/scan",
                headers=headers,
                json={"project_path": str(game_root), "provider": "gemini"},
            )
        ).json()["scan_id"]

        # SSRF validation on fallback_chain base_url fails fast with 400.
        bad_fb = await client.post(
            "/api/jobs",
            headers=headers,
            json={
                "scan_id": scan_id,
                "mode": "ai",
                "provider": "gemini",
                "fallback_chain": [
                    {
                        "provider": "openai_compat",
                        "model_id": "gpt-6-luna",
                        "base_url": "http://169.254.169.254/v1",
                    }
                ],
            },
        )
        assert bad_fb.status_code == 400

        # 1. Stage 2 failover: Gemini hits 429 RPD -> failover to Groq without re-running Stage 1.
        prof = GameStyleProfile(genre_and_tone="Fantasi", default_register="santai")
        j1_resp = await client.post(
            "/api/jobs",
            headers=headers,
            json={
                "scan_id": scan_id,
                "mode": "ai",
                "provider": "gemini",
                "profile_yaml": prof.to_yaml(),
                "fallback_chain": [{"provider": "groq", "model_id": "openai/gpt-oss-20b"}],
            },
        )
        assert j1_resp.status_code == 200
        assert j1_resp.json()["fallback_chain_remaining"] == 1
        j1_id = j1_resp.json()["job_id"]
        job1 = jm._get_job(j1_id)
        assert job1.task is not None
        await asyncio.wait_for(job1.task, timeout=10.0)

        snap1 = jm.get_snapshot(j1_id)
        assert snap1.status == "completed"
        assert snap1.provider == "groq"
        assert snap1.fallback_chain_remaining == 0
        assert mode["profiler_calls"] == 0
        assert "AIzaFbGeminiKey111111" not in snap1.model_dump_json()
        assert "gsk_FbGroqKey22222222" not in snap1.model_dump_json()

        parsed = extract_project(inspect_project(game_root))
        ws = jm._get_workspace(scan_id)
        with TranslationCache(ws.db_path) as cache:
            resolved, quar = resolve_cached_translations(parsed, cache, job_id=j1_id)
        assert not quar
        eligible = [u for u in parsed.units if not u.protected_logic and not u.unsupported]
        assert len(resolved) == len(eligible)

        # 2. Stage 1 failover: Gemini 402 on profiling -> DeepSeek runs Stage 1 & Stage 2.
        ws.style_profile_path.unlink(missing_ok=True)
        mode["scenario"] = "stage1_402"
        mode["profiler_calls"] = 0
        j2_resp = await client.post(
            "/api/jobs",
            headers=headers,
            json={
                "scan_id": scan_id,
                "mode": "ai",
                "provider": "gemini",
                "fallback_chain": [{"provider": "deepseek", "model_id": "deepseek-flash"}],
            },
        )
        assert j2_resp.status_code == 200
        j2_id = j2_resp.json()["job_id"]
        job2 = jm._get_job(j2_id)
        assert job2.task is not None
        await asyncio.wait_for(job2.task, timeout=10.0)
        snap2 = jm.get_snapshot(j2_id)
        assert snap2.status == "completed"
        assert snap2.provider == "deepseek"
        assert mode["profiler_calls"] == 2

        # 3. Exhausted chain pauses cleanly with last provider's pause_reason (uncached models).
        mode["scenario"] = "all_exhausted"
        j3_resp = await client.post(
            "/api/jobs",
            headers=headers,
            json={
                "scan_id": scan_id,
                "mode": "ai",
                "provider": "gemini",
                "model": "gemini-3.8-flash",
                "profile_yaml": prof.to_yaml(),
                "fallback_chain": [{"provider": "groq", "model_id": "qwen/qwen3.8-27b"}],
            },
        )
        j3_id = j3_resp.json()["job_id"]
        await async_wait_until(
            lambda: jm.get_snapshot(j3_id).status == "paused",
            timeout=10.0,
            interval=0.02,
            message="Fallback chain RPD job did not pause",
        )
        assert jm.get_snapshot(j3_id).status == "paused"
        assert jm.get_snapshot(j3_id).pause_reason == "quota_rpd"


@pytest.mark.anyio
async def test_web_api_conflict_409_guards_while_job_running(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lokarpg.translators.ai_client import DEFAULT_RATE_LIMITS_BY_PROVIDER

    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "gemini", (60000, None))
    game_root = _copy_fixture_game(tmp_path / "conflict_409_game")
    store = CredentialStore(keyring_backend=_FakeKeyring(), environ={})
    store.set_key("gemini", "AIzaConflictInitKey11111", persist="session")

    first_started = asyncio.Event()
    release_gate = asyncio.Event()

    class _GatedTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.url.host in {"clients5.google.com", "translate.googleapis.com"}:
                first_started.set()
                await release_gate.wait()
                queries = parse_qs(request.content.decode("utf-8"))["q"]
                return httpx.Response(200, json=[f"ID: {q}" for q in queries])
            return httpx.Response(200, json={})

    jm = JobManager(
        credential_store=store,
        transport=_GatedTransport(),
        keepalive_interval=0.05,
    )
    app = create_app(
        port=18470,
        session_token="c409-tok",
        credential_store=store,
        job_manager=jm,
        folder_picker=lambda: str(game_root),
    )
    headers = _auth_headers("c409-tok")

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
        scan_id = (
            await client.post(
                "/api/scan",
                headers=headers,
                json={"project_path": str(game_root), "provider": "gemini"},
            )
        ).json()["scan_id"]

        # Create a completed job first so we can verify import-xlsx conflict while a new job runs.
        done_job_id = (
            await client.post(
                "/api/jobs",
                headers=headers,
                json={"scan_id": scan_id, "mode": "free", "register": "santai"},
            )
        ).json()["job_id"]
        release_gate.set()
        done_job = jm._get_job(done_job_id)
        assert done_job.task is not None
        await asyncio.wait_for(done_job.task, timeout=10.0)
        assert jm.get_snapshot(done_job_id).status == "completed"

        # Now start a second job gated in running state (distinct register avoids cache hits).
        first_started.clear()
        release_gate.clear()
        running_job_id = (
            await client.post(
                "/api/jobs",
                headers=headers,
                json={"scan_id": scan_id, "mode": "free", "register": "formal"},
            )
        ).json()["job_id"]
        await asyncio.wait_for(first_started.wait(), timeout=2.0)

        # 1. While job is running, all mutation routes must reject with HTTP 409.
        assert (
            await client.post(
                "/api/jobs",
                headers=headers,
                json={"scan_id": scan_id, "mode": "free"},
            )
        ).status_code == 409

        assert (
            await client.post(
                "/api/scan",
                headers=headers,
                json={"project_path": str(game_root)},
            )
        ).status_code == 409

        # Multipart ZIP scan must fail with 409 BEFORE extracting/parsing invalid ZIP payload.
        assert (
            await client.post(
                "/api/scan",
                headers=headers,
                files={"file": ("bad.zip", b"not-a-zip", "application/zip")},
            )
        ).status_code == 409

        assert (await client.post("/api/pick-folder", headers=headers)).status_code == 409

        assert (
            await client.post(
                "/api/profile",
                headers=headers,
                json={"scan_id": scan_id, "provider": "gemini"},
            )
        ).status_code == 409

        assert (
            await client.post(
                "/api/credentials",
                headers=headers,
                json={"provider": "gemini", "api_key": "AIzaBlocked123", "persist": "session"},
            )
        ).status_code == 409

        assert (await client.delete("/api/credentials/gemini", headers=headers)).status_code == 409

        assert (
            await client.post(
                "/api/credentials/gemini/keys",
                headers=headers,
                json={"api_key": "AIzaBlockedPool123", "persist": "session"},
            )
        ).status_code == 409

        key_id = store.get_status("gemini").masked_keys[0].id
        assert (
            await client.delete(f"/api/credentials/gemini/keys/{key_id}", headers=headers)
        ).status_code == 409

        assert (
            await client.post(
                f"/api/jobs/{done_job_id}/import-xlsx",
                headers=headers,
                files={"file": ("review.xlsx", b"dummy", "application/octet-stream")},
            )
        ).status_code == 409

        # 2. Pause running job: credential mutations are ALLOWED (200),
        #    while starting another job on the same workspace DB is blocked (409).
        await client.post(f"/api/jobs/{running_job_id}/pause", headers=headers)
        release_gate.set()
        await async_wait_until(
            lambda: jm.get_snapshot(running_job_id).status == "paused",
            timeout=10.0,
            interval=0.02,
            message="Running job did not pause for 409 guard test",
        )
        assert jm.get_snapshot(running_job_id).status == "paused"

        add_pool = await client.post(
            "/api/credentials/gemini/keys",
            headers=headers,
            json={"api_key": "AIzaPausedAllowedPool99", "persist": "session"},
        )
        assert add_pool.status_code == 200
        new_kid = add_pool.json()["masked_keys"][-1]["id"]
        assert (
            await client.delete(f"/api/credentials/gemini/keys/{new_kid}", headers=headers)
        ).status_code == 200
        assert (
            await client.post(
                "/api/credentials",
                headers=headers,
                json={"provider": "gemini", "api_key": "AIzaPausedUpdated99", "persist": "session"},
            )
        ).status_code == 200

        assert (
            await client.post(
                "/api/jobs",
                headers=headers,
                json={"scan_id": scan_id, "mode": "free"},
            )
        ).status_code == 409

        await client.post(f"/api/jobs/{running_job_id}/cancel", headers=headers)
        running_job = jm._get_job(running_job_id)
        assert running_job.task is not None
        await asyncio.wait_for(running_job.task, timeout=5.0)


@pytest.mark.anyio
async def test_w5a_glossary_parse_and_serialize_contract() -> None:
    """Wave 5A: /api/glossary/parse & /api/glossary/serialize security, origin, and hash guards."""
    from lokarpg.web.security import MAX_RULES_YAML_BYTES

    store = CredentialStore(keyring_backend=_FakeKeyring(), environ={})
    app = create_app(port=18470, session_token="glos-tok", credential_store=store)
    headers = _auth_headers("glos-tok")

    profile_yaml = (
        "# Komentar profil\n"
        "version: 1\n"
        "game_title: TestQuest\n"
        "genre_and_tone: Fantasi hangat\n"
        "pronoun_matrix:\n"
        "  ALDRIC:\n"
        "    self_pronoun: aku\n"
        "    other_pronoun: kamu\n"
        "    tone: tenang\n"
        "glossary:\n"
        "  Zephyria:\n"
        "    target: Zephyria\n"
        "    mode: keep\n"
        "    confidence: high\n"
        "    category: Locations\n"
        "  Kuro:\n"
        "    target: Kuro\n"
        "    mode: keep\n"
        "    confidence: low\n"
        "    category: Actors\n"
    )
    custom_yaml = "glossary:\n  Aether:\n    target: Aether\n    mode: keep\n    category: Custom\n"

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
        # 1. Parse combined profile + custom glossary with origin & comment detection.
        parse_resp = await client.post(
            "/api/glossary/parse",
            headers=headers,
            json={"profile_yaml": profile_yaml, "custom_glossary_yaml": custom_yaml},
        )
        assert parse_resp.status_code == 200
        parsed = parse_resp.json()
        assert parsed["source_type"] == "both"
        assert parsed["has_comments"] is True
        by_src = {e["source"]: e for e in parsed["glossary"]}
        assert by_src["Zephyria"]["origin"] == "profile"
        assert by_src["Kuro"]["origin"] == "profile"
        assert by_src["Kuro"]["confidence"] == "low"
        assert by_src["Aether"]["origin"] == "custom"
        assert parsed["characters"][0]["speaker"] == "ALDRIC"
        assert parsed["meta"]["game_title"] == "TestQuest"

        # 2. Serialize custom_glossary: unedited profile low-conf entry NOT written; edited IS.
        ser_custom = await client.post(
            "/api/glossary/serialize",
            headers=headers,
            json={
                "target": "custom_glossary",
                "base_yaml": custom_yaml,
                "glossary": [
                    {
                        "source": "Kuro",
                        "target": "Kuro",
                        "mode": "keep",
                        "confidence": "low",
                        "category": "Actors",
                        "origin": "profile",
                        "edited": False,
                    },
                    {
                        "source": "Zephyria",
                        "target": "Zefiria",
                        "mode": "translate",
                        "confidence": "high",
                        "category": "Locations",
                        "origin": "profile",
                        "edited": True,
                    },
                    {
                        "source": "Aether",
                        "target": "Aether",
                        "mode": "keep",
                        "confidence": "high",
                        "category": "Custom",
                        "origin": "custom",
                        "edited": False,
                    },
                ],
                "dirty": True,
            },
        )
        assert ser_custom.status_code == 200
        sc_data = ser_custom.json()
        assert sc_data["changed"] is True
        assert "Kuro" not in sc_data["yaml"]
        assert "Zephyria" in sc_data["yaml"]
        assert "Zefiria" in sc_data["yaml"]
        assert "Aether" in sc_data["yaml"]

        # 3. Serialize profile: preserves characters, meta, and confidence.
        ser_prof = await client.post(
            "/api/glossary/serialize",
            headers=headers,
            json={
                "target": "profile",
                "base_yaml": profile_yaml,
                "glossary": [
                    {
                        "source": "Zephyria",
                        "target": "Zefiria",
                        "mode": "translate",
                        "confidence": "high",
                        "category": "Locations",
                        "origin": "profile",
                        "edited": True,
                    },
                    {
                        "source": "Kuro",
                        "target": "Kuro",
                        "mode": "keep",
                        "confidence": "low",
                        "category": "Actors",
                        "origin": "profile",
                        "edited": False,
                    },
                ],
                "dirty": True,
            },
        )
        assert ser_prof.status_code == 200
        sp_data = ser_prof.json()
        assert sp_data["changed"] is True
        assert "ALDRIC" in sp_data["yaml"]
        assert "TestQuest" in sp_data["yaml"]
        assert "confidence: low" in sp_data["yaml"]

        # 4. Short-circuit when !dirty or hashes match -> base_yaml verbatim, changed=False.
        no_dirty = await client.post(
            "/api/glossary/serialize",
            headers=headers,
            json={
                "target": "profile",
                "base_yaml": profile_yaml,
                "glossary": [],
                "dirty": False,
            },
        )
        assert no_dirty.status_code == 200
        assert no_dirty.json()["changed"] is False
        assert no_dirty.json()["yaml"] == profile_yaml

        same_hash = await client.post(
            "/api/glossary/serialize",
            headers=headers,
            json={
                "target": "profile",
                "base_yaml": profile_yaml,
                "glossary": [
                    {
                        "source": "Zephyria",
                        "target": "Zephyria",
                        "mode": "keep",
                        "confidence": "high",
                        "category": "Locations",
                        "origin": "profile",
                    },
                    {
                        "source": "Kuro",
                        "target": "Kuro",
                        "mode": "keep",
                        "confidence": "low",
                        "category": "Actors",
                        "origin": "profile",
                    },
                ],
                "dirty": True,
            },
        )
        assert same_hash.status_code == 200
        assert same_hash.json()["changed"] is False
        assert same_hash.json()["yaml"] == profile_yaml

        # 5. Errors: 400 (broken YAML & alias), 413 (> 512 KB), 422 (max_length > 5000).
        bad_yaml = await client.post(
            "/api/glossary/parse",
            headers=headers,
            json={"custom_glossary_yaml": "glossary: [unclosed"},
        )
        assert bad_yaml.status_code == 400

        alias_yaml = await client.post(
            "/api/glossary/parse",
            headers=headers,
            json={"custom_glossary_yaml": "a: &x\n  target: A\nb: *x\n"},
        )
        assert alias_yaml.status_code == 400

        oversized = await client.post(
            "/api/glossary/parse",
            headers=headers,
            json={"custom_glossary_yaml": "x: " + ("a" * (MAX_RULES_YAML_BYTES + 16))},
        )
        assert oversized.status_code == 413

        too_many = await client.post(
            "/api/glossary/serialize",
            headers=headers,
            json={
                "target": "custom_glossary",
                "glossary": [{"source": f"t{i}", "target": f"v{i}"} for i in range(5001)],
            },
        )
        assert too_many.status_code == 422

        # 6. Target=profile ignores origin=custom and keeps low-confidence base glossary hash.
        isolated_prof = await client.post(
            "/api/glossary/serialize",
            headers=headers,
            json={
                "target": "profile",
                "base_yaml": profile_yaml,
                "glossary": [
                    {
                        "source": "CustomOnly",
                        "target": "HanyaKustom",
                        "mode": "translate",
                        "confidence": "high",
                        "category": "Custom",
                        "origin": "custom",
                        "edited": True,
                    },
                    {
                        "source": "Zephyria",
                        "target": "Zephyria",
                        "mode": "keep",
                        "confidence": "high",
                        "category": "Locations",
                        "origin": "profile",
                        "edited": False,
                    },
                    {
                        "source": "Kuro",
                        "target": "KuroEditedIgnore",
                        "mode": "translate",
                        "confidence": "high",
                        "category": "Actors",
                        "origin": "profile",
                        "edited": False,
                    },
                ],
                "dirty": True,
            },
        )
        assert isolated_prof.status_code == 200
        iso_data = isolated_prof.json()
        assert iso_data["changed"] is False
        assert "CustomOnly" not in iso_data["yaml"]
        assert "KuroEditedIgnore" not in iso_data["yaml"]
        assert iso_data["glossary_hash"] == no_dirty.json()["glossary_hash"]

        # 7. _GlossarySerializeMeta enforces max_length bounds.
        bad_meta = await client.post(
            "/api/glossary/serialize",
            headers=headers,
            json={
                "target": "profile",
                "base_yaml": profile_yaml,
                "meta": {"prompt_avoid_words": ["x" * 201]},
            },
        )
        assert bad_meta.status_code == 422


def test_import_xlsx_for_job_rejects_oversized_bytes() -> None:
    """import_xlsx_for_job raises UploadTooLargeError when bytes exceed MAX_XLSX_BYTES."""
    import asyncio

    from lokarpg.web.job_manager import JobManager
    from lokarpg.web.security import MAX_XLSX_BYTES, UploadTooLargeError

    mgr = JobManager()
    with pytest.raises(UploadTooLargeError):
        asyncio.run(mgr.import_xlsx_for_job("job-any", b"x" * (MAX_XLSX_BYTES + 1)))


@pytest.mark.anyio
async def test_w5d_glossary_serialize_deletes_unedited_profile_term() -> None:
    """Deleting an unedited origin='profile' term returns changed=True and drops it."""
    app = create_app(port=18470, session_token="w5d-tok")
    headers = {
        "Origin": "http://127.0.0.1:18470",
        "X-Local-Token": "w5d-tok",
    }
    profile_yaml = (
        "genre_and_tone: Fantasy\n"
        "glossary:\n"
        "  Zephyria:\n"
        "    target: Zefiria\n"
        "    mode: translate\n"
        "    confidence: high\n"
        "    category: Locations\n"
        "  Kuro:\n"
        "    target: Kuro\n"
        "    mode: keep\n"
        "    confidence: low\n"
        "    category: Actors\n"
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
        resp = await client.post(
            "/api/glossary/serialize",
            headers=headers,
            json={
                "target": "profile",
                "base_yaml": profile_yaml,
                "glossary": [
                    {
                        "source": "Zephyria",
                        "target": "Zefiria",
                        "mode": "translate",
                        "confidence": "high",
                        "category": "Locations",
                        "origin": "profile",
                        "edited": False,
                    }
                ],
                "dirty": True,
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["changed"] is True
        assert "Kuro" not in data["yaml"]
        assert "Zephyria" in data["yaml"]
