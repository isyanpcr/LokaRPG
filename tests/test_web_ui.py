from __future__ import annotations

import asyncio
import io
import re
import struct
import tomllib
import zipfile
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

import lokarpg
from lokarpg.core.models import GameStyleProfile
from lokarpg.engines.rm_json.parser import DEFAULT_SYSTEM_DICT_PATH
from lokarpg.l10n.en_id.postedit import (
    DEFAULT_FORBIDDEN_WORDS_PATH,
    DEFAULT_POSTEDIT_RULES_PATH,
)
from lokarpg.translators.free_google import DEFAULT_SHORT_PHRASES_PATH
from lokarpg.web.job_manager import JobManager
from lokarpg.web.server import create_app

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE_ROOT = REPO_ROOT / "tests" / "fixtures" / "sample_mv_game"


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


@pytest.mark.anyio
async def test_web_ui_html_csp_static_assets_and_zero_external_cdns() -> None:
    app = create_app(port=18470, session_token="ui-tok-123")
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18470") as client:
        root = await client.get("/")
        assert root.status_code == 200
        assert "text/html" in root.headers.get("content-type", "")

        csp = root.headers.get("content-security-policy", "")
        assert "default-src 'self'" in csp
        assert "style-src 'self'" in csp
        assert "connect-src 'self'" in csp
        assert "object-src 'none'" in csp
        assert "base-uri 'none'" in csp
        assert "form-action 'self'" in csp
        assert "frame-ancestors 'none'" in csp
        assert "'unsafe-inline'" not in csp

        nonce_match = re.search(r"'nonce-([^']+)'", csp)
        assert nonce_match is not None
        nonce = nonce_match.group(1)

        html = root.text
        assert "<title>LokaRPG</title>" in html
        assert "<h1>LokaRPG</h1>" in html
        assert "Lokalisasi RPG Maker MV &amp; MZ (EN &rarr; ID)" in html
        assert f'<span class="version-label">v{lokarpg.__version__}</span>' in html
        assert f'<script nonce="{nonce}">window.__LOCAL_TOKEN__ = "ui-tok-123";</script>' in html
        assert '<link rel="icon"' in html
        assert '<link rel="apple-touch-icon"' in html
        assert 'src="/static/img/lokarpg_horizontal_light.png"' in html
        assert "/static/styles.css" in html
        assert "/static/app.js" in html
        assert 'data-artifact="mtool"' in html

        # 4-step wizard: Folder Game · Siapkan Mode · Proses · Hasil (no 5th step).
        step_pills = re.findall(r'class="step-pill"[^>]*data-step="(\d+)"', html)
        assert step_pills == ["1", "2", "3", "4"]
        assert ">Folder Game<" in html
        assert ">Siapkan Mode<" in html
        assert ">Proses<" in html
        assert ">Hasil<" in html
        assert 'id="step-5"' not in html
        assert 'id="btn-to-step-3"' not in html

        # Scan loading UX controls (spinner, inline banner, elapsed timer, Cancel button).
        assert 'id="btn-scan-path-label"' in html
        assert 'class="btn-spinner hidden"' in html
        assert 'id="scan-status-banner"' in html
        assert 'id="scan-status-text" role="status" aria-live="polite"' in html
        assert 'id="scan-elapsed"' in html
        assert 'id="btn-cancel-scan"' in html
        assert 'class="scan-progress-track"' in html

        # Merged Step 2 (Siapkan Mode): compact summary bar + collapsed <details> + mode switcher.
        step2_match = re.search(
            r'<section id="step-2"[^>]*>(.*?)</section>',
            html,
            re.DOTALL,
        )
        assert step2_match is not None
        step2_html = step2_match.group(1)
        assert 'id="btn-change-folder"' in step2_html
        assert 'id="scan-compact-total"' in step2_html
        assert 'id="scan-compact-breakdown"' in step2_html
        assert 'id="scan-details-disclosure"' in step2_html
        assert 'id="scan-details-summary"' in step2_html
        assert 'id="tab-mode-free"' in step2_html
        assert 'id="tab-mode-ai"' in step2_html
        assert 'id="btn-start-free"' in step2_html
        assert 'id="btn-start-free-label"' in step2_html
        assert 'id="btn-start-ai"' in step2_html
        assert 'id="btn-start-ai-label"' in step2_html

        # Step 3 (Proses) displays post-translation phase detail cleanly.
        assert 'id="live-phase-detail"' in html

        # Zero external CDNs, external URLs, inline event handlers, or inline styles.
        assert not re.search(r"https?://(?!(?:127\.0\.0\.1|localhost)\b)", html, re.IGNORECASE)
        assert not re.search(r"\son[a-z]+\s*=", html, re.IGNORECASE)
        assert not re.search(r"<[a-z][^>]*\sstyle\s*=", html, re.IGNORECASE)

        # Unrendered HTML template must not be exposed under /static/.
        assert (await client.get("/static/index.html")).status_code == 404

        css = await client.get("/static/styles.css")
        assert css.status_code == 200
        assert "text/css" in css.headers.get("content-type", "")
        assert not re.search(r"https?://", css.text, re.IGNORECASE)
        assert "prefers-reduced-motion" in css.text
        assert ".btn-primary .btn-spinner" in css.text

        js = await client.get("/static/app.js")
        assert js.status_code == 200
        assert "javascript" in js.headers.get("content-type", "")
        assert not re.search(r"https?://", js.text, re.IGNORECASE)
        assert "innerHTML" not in js.text
        assert "X-Local-Token" in js.text
        assert "/api/scan" in js.text
        assert "/api/estimate" in js.text
        assert "/api/profile" in js.text
        assert "/api/jobs" in js.text
        assert "AbortController" in js.text
        assert "aria-disabled" in js.text
        assert "Memindai…" in js.text
        assert "Menyiapkan terjemahan…" in js.text
        assert "isStartingJob" in js.text
        assert "Game berukuran besar" in js.text

        for img_url in (
            "/static/img/favicon-32x32.png",
            "/static/img/apple-touch-icon.png",
            "/static/img/lokarpg_horizontal_light.png",
        ):
            img_resp = await client.get(img_url)
            assert img_resp.status_code == 200, img_url
            assert img_resp.headers.get("content-type", "").startswith("image/png"), img_url
            assert img_resp.content[:8] == b"\x89PNG\r\n\x1a\n", img_url

        # Path traversal (slash and backslash) under /static must never leak repository files.
        trav = await client.get("/static/..%2F..%2Fpyproject.toml")
        assert trav.status_code in (400, 404)
        trav_win = await client.get("/static/..%5C..%5Cpyproject.toml")
        assert trav_win.status_code in (400, 404)

        # Provider dropdown, model preset dropdown, custom input, and /api/providers endpoint.
        assert 'id="ai-model-preset"' in html
        assert 'value="gemini-3.5-flash-lite"' in html
        assert 'value="mistral"' in html
        prov_resp = await client.get("/api/providers", headers={"X-Local-Token": "ui-tok-123"})
        assert prov_resp.status_code == 200
        prov_data = prov_resp.json()
        assert prov_data["default_provider"] == "gemini"
        assert "mistral" in prov_data["providers"]
        assert prov_data["providers"]["gemini"]["default_model"] == "gemini-3.5-flash-lite"
        assert prov_data["providers"]["mistral"]["paid_only"] is True


@pytest.mark.anyio
async def test_web_api_estimate_scan_breakdown_telemetry_and_summary(tmp_path: Path) -> None:
    game_root = _copy_fixture_game(tmp_path / "game")

    def free_handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        out: list[str] = []
        for idx, q in enumerate(queries):
            if idx == 0 and len(q.split()) >= 4:
                out.append(q)
            else:
                out.append(f"Terjemahan: {q}")
        return httpx.Response(200, json=out)

    jm = JobManager(transport=httpx.MockTransport(free_handler), keepalive_interval=0.05)
    app = create_app(port=18470, session_token="sum-tok", job_manager=jm)
    headers = {"X-Local-Token": "sum-tok", "Origin": "http://127.0.0.1:18470"}

    async with app.router.lifespan_context(app):
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        )
        async with client:
            scan_resp = await client.post(
                "/api/scan",
                headers=headers,
                json={"project_path": str(game_root), "provider": "gemini"},
            )
            assert scan_resp.status_code == 200
            scan_data = scan_resp.json()
            assert scan_data["display_names_count"] >= 1
            assert scan_data["map_files_count"] >= 1
            assert scan_data["protected_logic_count"] >= 1
            scan_id = scan_data["scan_id"]

            scan_get = await client.get(f"/api/scans/{scan_id}", headers=headers)
            assert scan_get.status_code == 200
            assert scan_get.json()["scan_id"] == scan_id
            assert (await client.get("/api/scans/missing", headers=headers)).status_code == 404

            est_ollama = await client.post(
                "/api/estimate",
                headers=headers,
                json={"scan_id": scan_id, "provider": "ollama", "model": "qwen3:8b"},
            )
            assert est_ollama.status_code == 200
            est_data = est_ollama.json()
            assert est_data["min_usd"] == 0.0
            assert est_data["max_usd"] == 0.0
            assert est_data["input_tokens"] > 0

            # Malformed non-dict YAML must return HTTP 400 (not 500).
            bad_yaml = await client.post(
                "/api/jobs",
                headers=headers,
                json={"scan_id": scan_id, "mode": "ai", "profile_yaml": "- item\n- item2\n"},
            )
            assert bad_yaml.status_code == 400

            job_resp = await client.post(
                "/api/jobs",
                headers=headers,
                json={"scan_id": scan_id, "mode": "free", "register": "santai"},
            )
            assert job_resp.status_code == 200
            job_id = job_resp.json()["job_id"]

            jobs_list = await client.get("/api/jobs", headers=headers)
            assert jobs_list.status_code == 200
            assert any(j["job_id"] == job_id for j in jobs_list.json())

            for _ in range(100):
                snap = (await client.get(f"/api/jobs/{job_id}", headers=headers)).json()
                if snap["status"] == "completed":
                    break
                await asyncio.sleep(0.02)
            assert snap["status"] == "completed"
            assert "cache_hits" in snap
            assert "retries" in snap

            # Corrupt .xlsx ZIP missing [Content_Types].xml must return HTTP 400 (not 500).
            bad_xlsx_buf = io.BytesIO()
            with zipfile.ZipFile(bad_xlsx_buf, "w") as zf:
                zf.writestr("xl/workbook.xml", "<broken/>")
            bad_xlsx_resp = await client.post(
                f"/api/jobs/{job_id}/import-xlsx",
                headers=headers,
                files={
                    "file": (
                        "bad.xlsx",
                        bad_xlsx_buf.getvalue(),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
            )
            assert bad_xlsx_resp.status_code == 400

            summary_resp = await client.get(f"/api/jobs/{job_id}/summary", headers=headers)
            assert summary_resp.status_code == 200
            summary = summary_resp.json()
            assert summary["coverage"]["total_units"] == snap["total_units"]
            assert isinstance(summary["qa_flagged_items"], list)
            assert len(summary["qa_flagged_items"]) >= 1
            assert len(summary["preview_samples"]) >= 1
            first_sample = summary["preview_samples"][0]
            assert first_sample["source_en"]
            assert first_sample["translation_id"]

            assert (await client.get("/api/jobs/missing/summary", headers=headers)).status_code == (
                404
            )


def test_run_bat_packaging_version_and_indonesian_readme() -> None:
    assert re.fullmatch(r"\d+\.\d+\.\d+", lokarpg.__version__)
    with pytest.raises(TypeError):
        GameStyleProfile.from_yaml("- item\n")

    for res_path in (
        DEFAULT_SYSTEM_DICT_PATH,
        DEFAULT_SHORT_PHRASES_PATH,
        DEFAULT_POSTEDIT_RULES_PATH,
        DEFAULT_FORBIDDEN_WORDS_PATH,
    ):
        assert res_path.is_file()
        assert "lokarpg" in res_path.parts

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == lokarpg.__version__
    scripts = pyproject["project"]["scripts"]
    assert scripts["lokarpg"] == "lokarpg.cli:main"
    assert scripts["mv-id"] == "lokarpg.cli:main"
    urls = pyproject["project"]["urls"]
    assert urls["Homepage"] == "https://github.com/isyanpcr/LokaRPG"
    assert urls["Repository"] == "https://github.com/isyanpcr/LokaRPG"
    assert urls["Issues"] == "https://github.com/isyanpcr/LokaRPG/issues"
    pkg_data = pyproject["tool"]["setuptools"]["package-data"]
    assert "lokarpg" in pkg_data
    assert "data/*" in pkg_data["lokarpg"]
    assert "data/**/*" in pkg_data["lokarpg"]
    assert any("web/static" in pat for pat in pkg_data["lokarpg"])
    assert "web/templates/*" in pkg_data["lokarpg"]

    license_txt = (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "MIT License" in license_txt
    assert "Copyright (c) 2026 isyanpcr" in license_txt

    run_bat = (REPO_ROOT / "run.bat").read_text(encoding="utf-8")
    assert 'cd /d "%~dp0"' in run_bat
    assert "sys.version_info >= (3, 11)" in run_bat
    assert "py -3" in run_bat
    assert ".venv\\Scripts\\python.exe" in run_bat
    assert "import lokarpg, fastapi, uvicorn, multipart, keyring" in run_bat
    assert "-m pip install -e ." in run_bat
    assert "-m lokarpg.cli web" in run_bat

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    for required_topic in (
        "[Fitur](#kenapa-lokarpg) · [Cara Pakai](#cara-pakai)",
        "LokaRPG",
        "https://github.com/isyanpcr/LokaRPG",
        "benchmarks/REPORT.md",
        "run.bat",
        "mv-id",
        "lokarpg",
        "Ollama",
        "patch-id.zip",
        "patch-delta.json",
    ):
        assert required_topic in readme


def test_readme_logo_assets_exist_with_valid_dimensions() -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    for rel_path in (
        "docs/assets/lokarpg_horizontal_dark.png",
        "docs/assets/lokarpg_horizontal_light.png",
    ):
        asset_path = REPO_ROOT / rel_path
        assert asset_path.is_file(), rel_path
        raw = asset_path.read_bytes()
        assert raw[:8] == b"\x89PNG\r\n\x1a\n", rel_path
        width, height = struct.unpack(">II", raw[16:24])
        assert (width, height) == (1500, 500), rel_path
        assert rel_path in readme
