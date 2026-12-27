"""Wave 9 v0.4.8 TDD tests: WYSIWYG Textbox Simulator & 1-Click Proof Card."""

from __future__ import annotations

import asyncio
import io
import json
import re
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from conftest import async_wait_until
from PIL import Image

from lokarpg.core.models import (
    DatabaseTerms,
    FontInfo,
    LayoutConfig,
    PluginFlags,
    ProjectProfile,
)
from lokarpg.engines.base import get_engine_spec
from lokarpg.web.job_manager import JobManager
from lokarpg.web.security import CredentialStore
from lokarpg.web.server import create_app

REPO_ROOT = Path(__file__).resolve().parents[1]
INDEX_HTML = REPO_ROOT / "src" / "lokarpg" / "web" / "templates" / "index.html"
EDITOR_JS = REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "editor.js"
APP_JS = REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "app.js"
STYLES_CSS = REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "styles.css"
HEADERS = {"X-Local-Token": "w9-tok", "Origin": "http://127.0.0.1:18470"}


def _make_png_bytes(width: int, height: int, color: tuple[int, int, int, int]) -> bytes:
    img = Image.new("RGBA", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _encrypt_rm_image(png_bytes: bytes, hex_key: str) -> bytes:
    header = bytes.fromhex("5250474d560000000003010000000000")
    key = bytes.fromhex(hex_key)
    first16 = bytes(b ^ k for b, k in zip(png_bytes[:16], key, strict=True))
    return header + first16 + png_bytes[16:]


def _make_window_png_bytes(swatches: dict[int, tuple[int, int, int]]) -> bytes:
    img = Image.new("RGBA", (192, 192), (16, 20, 32, 255))
    for n, rgb in swatches.items():
        x0 = 96 + (n % 8) * 12
        y0 = 144 + (n // 8) * 12
        for x in range(x0, x0 + 12):
            for y in range(y0, y0 + 12):
                img.putpixel((x, y), (*rgb, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_face_sheet_bytes() -> bytes:
    img = Image.new("RGBA", (576, 288), (0, 0, 0, 255))
    colors = [
        (220, 40, 40, 255),
        (40, 220, 40, 255),
        (40, 40, 220, 255),
        (220, 220, 40, 255),
        (220, 40, 220, 255),
        (40, 220, 220, 255),
        (180, 120, 60, 255),
        (240, 240, 240, 255),
    ]
    for idx, col in enumerate(colors):
        cx = (idx % 4) * 144
        cy = (idx // 4) * 144
        cell = Image.new("RGBA", (144, 144), col)
        img.paste(cell, (cx, cy))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_minimal_mz_project(root: Path, *, encrypt: bool = False) -> tuple[Path, str]:
    key_hex = "d41d8cd98f00b204e9800998ecf8427e"
    data_dir = root / "data"
    faces_dir = root / "img" / "faces"
    sys_img_dir = root / "img" / "system"
    data_dir.mkdir(parents=True, exist_ok=True)
    faces_dir.mkdir(parents=True, exist_ok=True)
    sys_img_dir.mkdir(parents=True, exist_ok=True)
    (root / "package.json").write_text('{"name":"w9"}', encoding="utf-8")

    system_obj = {
        "gameTitle": "Wave9 Test Game",
        "locale": "en_US",
        "currencyUnit": "G",
        "hasEncryptedImages": encrypt,
        "encryptionKey": key_hex if encrypt else "",
        "advanced": {"fontSize": 26, "uiAreaWidth": 816},
    }
    (data_dir / "System.json").write_text(json.dumps(system_obj), encoding="utf-8")
    (data_dir / "Actors.json").write_text(
        json.dumps([None, {"id": 1, "name": "Alden", "faceName": "Actor1", "faceIndex": 0}]),
        encoding="utf-8",
    )
    (data_dir / "MapInfos.json").write_text(
        json.dumps([None, {"id": 1, "name": "Town"}]), encoding="utf-8"
    )
    (data_dir / "Map001.json").write_text(
        json.dumps(
            {
                "displayName": "Town",
                "events": [
                    None,
                    {
                        "id": 1,
                        "name": "EV001",
                        "pages": [
                            {
                                "list": [
                                    {
                                        "code": 101,
                                        "indent": 0,
                                        "parameters": ["Actor1", 2, 1, 2, "Alden"],
                                    },
                                    {
                                        "code": 401,
                                        "indent": 0,
                                        "parameters": ["\\C[2]Hello\\C[0] world!"],
                                    },
                                    {"code": 0, "indent": 0, "parameters": []},
                                ]
                            }
                        ],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    for name in (
        "Classes.json",
        "Skills.json",
        "Items.json",
        "Weapons.json",
        "Armors.json",
        "Enemies.json",
        "Troops.json",
        "States.json",
        "CommonEvents.json",
    ):
        (data_dir / name).write_text("[null]", encoding="utf-8")

    face_png = _make_face_sheet_bytes()
    win_png = _make_window_png_bytes({0: (250, 250, 250), 2: (255, 120, 108)})
    if encrypt:
        (faces_dir / "Actor1.png_").write_bytes(_encrypt_rm_image(face_png, key_hex))
        (sys_img_dir / "Window.png_").write_bytes(_encrypt_rm_image(win_png, key_hex))
    else:
        (faces_dir / "Actor1.png").write_bytes(face_png)
        (sys_img_dir / "Window.png").write_bytes(win_png)
    return root, key_hex


def test_engine_spec_and_layout_config_line_height() -> None:
    from lokarpg.core.layout import FACE_HEIGHT_PX, FACE_WIDTH_PX

    assert get_engine_spec("mv").default_line_height == 36
    assert get_engine_spec("mz").default_line_height == 36
    assert LayoutConfig().line_height == 36
    assert FACE_WIDTH_PX == 144
    assert FACE_HEIGHT_PX == 144


def test_decrypt_rm_image_and_path_traversal_guard(tmp_path: Path) -> None:
    from lokarpg.core.preview_assets import decrypt_rm_image_bytes, load_face_portrait_png

    key_hex = "d41d8cd98f00b204e9800998ecf8427e"
    plain_png = _make_face_sheet_bytes()
    enc = _encrypt_rm_image(plain_png, key_hex)

    # Pure in-memory decryption returns valid PNG bytes.
    decrypted = decrypt_rm_image_bytes(enc, key_hex)
    assert decrypted == plain_png
    assert decrypted.startswith(b"\x89PNG\r\n\x1a\n")

    # Wrong key or truncated payload raises ValueError.
    with pytest.raises(ValueError):
        decrypt_rm_image_bytes(enc, "00" * 16)
    with pytest.raises(ValueError):
        decrypt_rm_image_bytes(b"short", key_hex)
    with pytest.raises(ValueError):
        decrypt_rm_image_bytes(enc, "not-a-hex-key")

    # Encrypted MZ .png_ crops cell index 2 (blue) to 144x144.
    mz_root, mz_key = _make_minimal_mz_project(tmp_path / "mz", encrypt=True)
    cropped = load_face_portrait_png(mz_root, "Actor1", 2, encryption_key=mz_key)
    assert cropped is not None
    with Image.open(io.BytesIO(cropped)) as im:
        assert im.size == (144, 144)
        assert im.getpixel((10, 10))[:3] == (40, 40, 220)

    # Encrypted MV .rpgmvp also works.
    mv_root = tmp_path / "mv"
    (mv_root / "www" / "img" / "faces").mkdir(parents=True)
    (mv_root / "www" / "img" / "faces" / "Hero.rpgmvp").write_bytes(enc)
    mv_cropped = load_face_portrait_png(mv_root, "Hero", 1, encryption_key=key_hex)
    assert mv_cropped is not None
    with Image.open(io.BytesIO(mv_cropped)) as im:
        assert im.size == (144, 144)
        assert im.getpixel((10, 10))[:3] == (40, 220, 40)

    # Unencrypted .png works without key.
    plain_root, _ = _make_minimal_mz_project(tmp_path / "plain", encrypt=False)
    plain_cropped = load_face_portrait_png(plain_root, "Actor1", 0)
    assert plain_cropped is not None
    with Image.open(io.BytesIO(plain_cropped)) as im:
        assert im.size == (144, 144)
        assert im.getpixel((10, 10))[:3] == (220, 40, 40)

    # Path traversal and invalid inputs rejected.
    for bad_name in ("../secret", "foo/bar", "foo\\bar", "Actor1\x00", ""):
        with pytest.raises(ValueError):
            load_face_portrait_png(plain_root, bad_name, 0)
    with pytest.raises(ValueError):
        load_face_portrait_png(plain_root, "Actor1", 8)


def test_window_palette_extraction_and_fallback(tmp_path: Path) -> None:
    from lokarpg.core.preview_assets import DEFAULT_MV_PALETTE, extract_window_palette

    root, key_hex = _make_minimal_mz_project(tmp_path / "enc_win", encrypt=True)
    palette = extract_window_palette(root, encryption_key=key_hex)
    assert len(palette) == 32
    assert palette[0].lower() == "#fafafa"
    assert palette[2].lower() == "#ff786c"

    # Missing Window.png returns DEFAULT_MV_PALETTE fallback of length 32.
    empty_dir = tmp_path / "no_win"
    empty_dir.mkdir()
    fallback = extract_window_palette(empty_dir)
    assert len(fallback) == 32
    assert tuple(fallback) == tuple(DEFAULT_MV_PALETTE)


def test_preview_layout_pillow_metric_parity(tmp_path: Path) -> None:
    from lokarpg.core.layout import TextWidthMeasurer
    from lokarpg.core.preview_assets import DEFAULT_MV_PALETTE, build_preview_layout

    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=tmp_path / "data",
        game_title="Metric Test",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
    )
    cfg = LayoutConfig(box_width=816, padding=36, face_indent=168, font_size=28, line_height=36)
    measurer = TextWidthMeasurer(profile, config=cfg, force_fallback=True)

    sample = "\\C[2]\\I[5]Hello \\{\\FS[32]World\\}\\C[0]\nLine 2\nLine 3\nLine 4\nLine 5"
    res_face = build_preview_layout(
        sample,
        cfg,
        measurer,
        has_face=True,
        palette=DEFAULT_MV_PALETTE,
        max_lines=4,
    )
    res_no_face = build_preview_layout(
        sample,
        cfg,
        measurer,
        has_face=False,
        palette=DEFAULT_MV_PALETTE,
        max_lines=4,
    )

    assert res_face["max_width_px"] == pytest.approx(cfg.effective_width(has_face=True))
    assert res_no_face["max_width_px"] == pytest.approx(cfg.effective_width(has_face=False))
    assert res_face["max_width_px"] < res_no_face["max_width_px"]
    assert res_face["overflow_row"] is True
    assert len(res_face["lines"]) == 5

    line0_tokens = res_face["lines"][0]["tokens"]
    assert any(t["kind"] == "icon" for t in line0_tokens)
    assert any(t["kind"] == "text" and t["color_index"] == 2 for t in line0_tokens)
    assert any(t["kind"] == "text" and t["font_size"] == 32 for t in line0_tokens)


def test_preview_and_face_asset_endpoints(tmp_path: Path) -> None:
    game_root, _ = _make_minimal_mz_project(tmp_path / "game", encrypt=True)
    store = CredentialStore(environ={})

    def free_handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        return httpx.Response(200, json=[f"ID: {q}" for q in queries])

    jm = JobManager(
        credential_store=store,
        transport=httpx.MockTransport(free_handler),
        keepalive_interval=0.05,
    )
    app = create_app(port=18470, session_token="w9-tok", credential_store=store, job_manager=jm)

    async def run() -> None:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:18470",
            ) as client,
        ):
            scan_resp = await client.post(
                "/api/scan",
                headers=HEADERS,
                json={"project_path": str(game_root)},
            )
            assert scan_resp.status_code == 200
            scan_id = scan_resp.json()["scan_id"]

            start_resp = await client.post(
                "/api/jobs",
                headers=HEADERS,
                json={"scan_id": scan_id, "mode": "free"},
            )
            assert start_resp.status_code in (200, 201, 202)
            job_id = start_resp.json()["job_id"]

            async def _poll_completed() -> bool:
                st = await client.get(f"/api/jobs/{job_id}", headers=HEADERS)
                if st.status_code != 200:
                    return False
                status = st.json().get("status")
                if status == "completed":
                    return True
                if status in ("failed", "cancelled", "paused"):
                    raise AssertionError(f"Job ended unexpectedly: {st.json()}")
                return False

            await async_wait_until(
                _poll_completed,
                timeout=10.0,
                interval=0.05,
                message="Timed out waiting for job completion",
            )

            units_resp = await client.get(f"/api/jobs/{job_id}/units", headers=HEADERS)
            assert units_resp.status_code == 200
            items = units_resp.json()["units"]
            dlg_unit = next(u for u in items if u["bucket"] == "DIALOGUE")
            unit_id = dlg_unit["unit_id"]

            # Preview without body override.
            p1 = await client.post(f"/api/jobs/{job_id}/units/{unit_id}/preview", headers=HEADERS)
            assert p1.status_code == 200
            d1 = p1.json()
            assert len(d1["palette"]) == 32
            assert d1["has_face"] is True
            assert d1["face_name"] == "Actor1"
            assert d1["face_index"] == 2
            assert d1["window_background"] == 1
            assert d1["window_position"] == 2
            assert d1["layout"]["max_width_px"] > 0

            # Preview with draft text override.
            p2 = await client.post(
                f"/api/jobs/{job_id}/units/{unit_id}/preview",
                headers=HEADERS,
                json={"text": "B1\nB2\nB3\nB4\nB5"},
            )
            assert p2.status_code == 200
            assert p2.json()["layout"]["overflow_row"] is True

            # Face PNG endpoint returns 144x144 image/png with nosniff.
            face_resp = await client.get(
                f"/api/jobs/{job_id}/assets/face",
                params={"name": "Actor1", "index": 2},
                headers=HEADERS,
            )
            assert face_resp.status_code == 200
            assert face_resp.headers["content-type"] == "image/png"
            assert face_resp.headers.get("x-content-type-options") == "nosniff"
            with Image.open(io.BytesIO(face_resp.content)) as im:
                assert im.size == (144, 144)

            # Reject traversal name and out-of-range index.
            bad_name = await client.get(
                f"/api/jobs/{job_id}/assets/face",
                params={"name": "../secret", "index": 0},
                headers=HEADERS,
            )
            assert bad_name.status_code in (400, 422)
            bad_idx = await client.get(
                f"/api/jobs/{job_id}/assets/face",
                params={"name": "Actor1", "index": 8},
                headers=HEADERS,
            )
            assert bad_idx.status_code in (400, 422)

    asyncio.run(run())


def test_wysiwyg_modal_proof_card_and_csp_zero_sinks() -> None:
    html = INDEX_HTML.read_text(encoding="utf-8")
    editor_js = EDITOR_JS.read_text(encoding="utf-8")
    app_js = APP_JS.read_text(encoding="utf-8")
    css = STYLES_CSS.read_text(encoding="utf-8")

    for token in (
        'id="wysiwyg-preview-backdrop"',
        'id="wysiwyg-preview-modal"',
        'id="wysiwyg-preview-canvas"',
        'id="btn-export-proof-card"',
    ):
        assert token in html, token

    # Keep exactly 2 .editor-toolbar-row wrappers.
    toolbar_match = re.search(
        r'<div class="editor-toolbar">(.*?)<div\s+id="editor-reset-confirm"',
        html,
        re.DOTALL,
    )
    assert toolbar_match is not None
    assert toolbar_match.group(1).count('class="editor-toolbar-row"') == 2

    # Canvas rendering & proof card exporter live in editor.js.
    assert 'getContext("2d")' in editor_js or "getContext('2d')" in editor_js
    assert "exportProofCardPng" in editor_js
    assert "btn-preview-unit" in editor_js

    # Mobile touch target >= 44px for preview and proof card buttons.
    m640 = re.search(r"@media\s*\(\s*max-width:\s*640px\s*\)\s*\{(.*?)\n\}", css, re.DOTALL)
    assert m640 is not None
    assert ".btn-preview-unit" in m640.group(1)
    assert "btn-export-proof-card" in m640.group(1)
    assert ".wysiwyg-canvas" in css

    # Strict CSP and zero DOM sinks.
    assert not re.search(r"<[a-z][^>]*\sstyle\s*=", html, re.IGNORECASE)
    assert not re.search(r"\son[a-z]+\s*=", html, re.IGNORECASE)
    for name, src in (("editor.js", editor_js), ("app.js", app_js)):
        for sink in (
            "innerHTML",
            "outerHTML",
            "insertAdjacentHTML",
            "document.write",
            "eval(",
            "new Function",
            ".style.",
            "cssText",
            "javascript:",
            "setAttribute('on",
            'setAttribute("on',
        ):
            assert sink not in src, f"{sink!r} found in {name}"
