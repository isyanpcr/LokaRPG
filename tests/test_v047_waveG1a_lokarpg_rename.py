"""Wave G1a TDD tests: .lokarpg workspace dir, legacy .rpgmv_id fallback, and game patch zip."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import zipfile
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from conftest import async_wait_until

from lokarpg import _paths
from lokarpg.cli import main as cli_main
from lokarpg.core.custom_rules import _infer_rpgmv_id_project_root
from lokarpg.web.job_manager import JobManager
from lokarpg.web.security import UnsafeArchiveError, safe_extract_zip
from lokarpg.web.server import PinnedFileResponse, create_app

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_ROOT = REPO_ROOT / "tests" / "fixtures" / "sample_mv_game"
HEADERS = {"X-Local-Token": "g1a-tok", "Origin": "http://127.0.0.1:18470"}


def _make_mv_project(dst_root: Path, *, game_title: str = "Chronicles of Silverbrook") -> Path:
    src_data = FIXTURE_ROOT / "www" / "data"
    dst_www = dst_root / "www"
    (dst_www / "data").mkdir(parents=True, exist_ok=True)
    (dst_www / "js" / "plugins").mkdir(parents=True, exist_ok=True)
    (dst_www / "fonts").mkdir(parents=True, exist_ok=True)
    for src_file in src_data.glob("*.json"):
        data = src_file.read_bytes()
        if src_file.name == "System.json":
            parsed = json.loads(data.decode("utf-8"))
            parsed["gameTitle"] = game_title
            data = json.dumps(parsed, ensure_ascii=False).encode("utf-8")
        (dst_www / "data" / src_file.name).write_bytes(data)
    for rel in (Path("js") / "plugins.js", Path("fonts") / "gamefont.css"):
        src_p = FIXTURE_ROOT / "www" / rel
        if src_p.is_file():
            (dst_www / rel).write_bytes(src_p.read_bytes())
    return dst_root


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _create_dir_link(link_path: Path, target_dir: Path) -> None:
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            pytest.skip(f"Junction creation unavailable: {proc.stderr.strip()}")
    else:
        os.symlink(target_dir, link_path, target_is_directory=True)


def test_workspace_constants_and_resolution_rules(tmp_path: Path) -> None:
    assert _paths.WORKSPACE_DIR_NAME == ".lokarpg"
    assert _paths.LEGACY_WORKSPACE_DIR_NAME == ".rpgmv_id"
    assert _paths.WORKSPACE_DIR_NAMES == (".lokarpg", ".rpgmv_id")

    # New project defaults to .lokarpg.
    fresh = _make_mv_project(tmp_path / "fresh")
    assert _paths.resolve_game_work_dir(fresh) == fresh.resolve() / ".lokarpg"

    # Legacy project with only .rpgmv_id stays on .rpgmv_id.
    legacy = _make_mv_project(tmp_path / "legacy")
    legacy_dir = legacy / ".rpgmv_id"
    legacy_dir.mkdir()
    assert _paths.resolve_game_work_dir(legacy) == legacy.resolve() / ".rpgmv_id"

    # When both exist, .lokarpg takes precedence.
    both = _make_mv_project(tmp_path / "both")
    (both / ".rpgmv_id").mkdir()
    (both / ".lokarpg").mkdir()
    assert _paths.resolve_game_work_dir(both) == both.resolve() / ".lokarpg"


@pytest.mark.parametrize("dir_name", [".lokarpg", ".rpgmv_id"])
def test_resolve_game_work_dir_rejects_symlink_or_junction(tmp_path: Path, dir_name: str) -> None:
    project = _make_mv_project(tmp_path / f"esc_{dir_name.strip('.')}")
    outside = tmp_path / f"outside_{dir_name.strip('.')}"
    outside.mkdir()
    link = project / dir_name
    _create_dir_link(link, outside)

    with pytest.raises(ValueError, match="symlink|junction|escapes"):
        _paths.resolve_game_work_dir(project)


def test_resolve_game_work_dir_catches_broken_link_on_lokarpg(tmp_path: Path) -> None:
    project = _make_mv_project(tmp_path / "broken_new")
    missing_target = tmp_path / "deleted_outside"
    missing_target.mkdir()
    _create_dir_link(project / ".lokarpg", missing_target)
    missing_target.rmdir()

    with pytest.raises(ValueError, match="symlink|junction|escapes"):
        _paths.resolve_game_work_dir(project)


def test_infer_workspace_project_root_supports_new_and_legacy(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    assert _paths.infer_workspace_project_root(proj / ".lokarpg" / "style_profile.yaml") == proj
    assert _paths.infer_workspace_project_root(proj / ".LOKARPG" / "custom_glossary.yaml") == proj
    assert _paths.infer_workspace_project_root(proj / ".rpgmv_id" / "custom_qa_rules.yaml") == proj
    assert _infer_rpgmv_id_project_root(proj / ".lokarpg" / "custom_glossary.yaml") == proj
    assert _infer_rpgmv_id_project_root(proj / ".rpgmv_id" / "custom_glossary.yaml") == proj
    assert _paths.infer_workspace_project_root(proj / "custom" / "style.yaml") is None


@pytest.mark.parametrize(
    ("member_name", "expected_match"),
    [
        (".lokarpg/cache.db", r"\.lokarpg"),
        (".LOKARPG/style_profile.yaml", r"\.lokarpg"),
        ("MyGame/www/.LokaRPG/custom_qa_rules.yaml", r"\.lokarpg"),
        (".rpgmv_id/cache.db", r"\.rpgmv_id"),
        ("MyGame/.RPGMV_ID/style_profile.yaml", r"\.rpgmv_id"),
    ],
)
def test_safe_extract_zip_rejects_lokarpg_and_legacy_rpgmv_id(
    tmp_path: Path,
    member_name: str,
    expected_match: str,
) -> None:
    payload = _make_zip_bytes(
        {
            "www/data/System.json": b'{"gameTitle":"Demo"}',
            member_name: b"bad: true\n",
        }
    )
    with pytest.raises(UnsafeArchiveError, match=expected_match):
        safe_extract_zip(payload, tmp_path / "out")


def test_build_patch_zip_filename_sanitization_and_fallbacks(tmp_path: Path) -> None:
    # Normal game title with spaces.
    assert (
        _paths.build_patch_zip_filename("Chronicles of Silverbrook", tmp_path / "ignored")
        == "Chronicles_of_Silverbrook_patch_id.zip"
    )
    # Non-ASCII / JP title preserved cleanly.
    assert (
        _paths.build_patch_zip_filename("勇者の冒険: Quest", tmp_path / "ignored")
        == "勇者の冒険_Quest_patch_id.zip"
    )
    # Illegal Windows chars, control chars, and repeated spaces.
    assert (
        _paths.build_patch_zip_filename('My<>:"/\\|?*Game\x00\x1f  2.. ', tmp_path / "ignored")
        == "My_Game_2_patch_id.zip"
    )
    # Generic placeholder falls back to project_root.name.
    assert (
        _paths.build_patch_zip_filename("Proyek RPG Maker MV/MZ", tmp_path / "Silver_Chronicle")
        == "Silver_Chronicle_patch_id.zip"
    )
    # Temp upload dir prefix mv-id-scan-* is ignored.
    assert (
        _paths.build_patch_zip_filename("", tmp_path / "mv-id-scan-abc123")
        == "lokarpg_patch_id.zip"
    )
    # Windows reserved device names are never emitted as stem.
    for reserved in ("CON", "PRN", "AUX", "NUL", "COM1", "LPT9", "con.txt"):
        assert _paths.build_patch_zip_filename(reserved, None) == "lokarpg_patch_id.zip"
    # Reserved title falls back to safe folder name when available.
    assert _paths.build_patch_zip_filename("NUL", tmp_path / "SafeGame") == "SafeGame_patch_id.zip"
    # Long stem capped at <= 60 chars.
    long_name = "A" * 120
    result = _paths.build_patch_zip_filename(long_name, None)
    assert result.endswith("_patch_id.zip")
    stem = result[: -len("_patch_id.zip")]
    assert 0 < len(stem) <= 60
    # Empty inputs use ultimate fallback.
    assert _paths.build_patch_zip_filename(None, None) == "lokarpg_patch_id.zip"


def test_cli_export_defaults_to_lokarpg_and_game_patch_zip_and_legacy_fallback(
    tmp_path: Path,
) -> None:
    fresh_game = _make_mv_project(tmp_path / "fresh_game", game_title="Moonlight Tale")
    rc_fresh = cli_main(
        [
            "translate",
            str(fresh_game),
            "--mode",
            "free",
            "--no-progress",
            "--quiet",
        ],
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200, json=[f"ID:{q}" for q in parse_qs(req.content.decode())["q"]]
            )
        ),
    )
    assert rc_fresh == 0
    assert (fresh_game / ".lokarpg" / "cache.db").is_file()
    assert not (fresh_game / ".rpgmv_id").exists()

    rc_exp = cli_main(["export", str(fresh_game), "--no-progress", "--quiet"])
    assert rc_exp == 0
    assert (fresh_game / ".lokarpg" / "Moonlight_Tale_patch_id.zip").is_file()

    # Legacy project with existing .rpgmv_id resumes/exports inside .rpgmv_id.
    legacy_game = _make_mv_project(tmp_path / "legacy_game", game_title="Old Hero")
    (legacy_game / ".rpgmv_id").mkdir()
    rc_legacy = cli_main(["export", str(legacy_game), "--no-progress", "--quiet"])
    assert rc_legacy == 0
    assert (legacy_game / ".rpgmv_id" / "Old_Hero_patch_id.zip").is_file()
    assert not (legacy_game / ".lokarpg").exists()


def test_pinned_file_response_content_disposition_ascii_and_rfc5987(tmp_path: Path) -> None:
    sample = tmp_path / "patch-id.r1.zip"
    sample.write_bytes(b"PK\x05\x06" + b"\x00" * 18)

    resp_ascii = PinnedFileResponse(
        path=sample,
        filename="Moonlight_Tale_patch_id.zip",
        media_type="application/zip",
        release_pin=lambda: None,
    )
    cd_ascii = resp_ascii.headers.get("content-disposition", "")
    assert cd_ascii == 'attachment; filename="Moonlight_Tale_patch_id.zip"'

    resp_jp = PinnedFileResponse(
        path=sample,
        filename="勇者の冒険_patch_id.zip",
        media_type="application/zip",
        release_pin=lambda: None,
    )
    cd_jp = resp_jp.headers.get("content-disposition", "")
    assert 'filename="lokarpg_patch_id.zip"' in cd_jp
    assert "filename*=UTF-8''" in cd_jp
    assert "%E5%8B%87%E8%80%85" in cd_jp

    resp_mix = PinnedFileResponse(
        path=sample,
        filename="勇者_Quest_patch_id.zip",
        media_type="application/zip",
        release_pin=lambda: None,
    )
    cd_mix = resp_mix.headers.get("content-disposition", "")
    assert 'filename="Quest_patch_id.zip"' in cd_mix
    assert "filename*=UTF-8''" in cd_mix


@pytest.mark.anyio
async def test_web_api_uses_lokarpg_and_sends_game_patch_zip_headers(tmp_path: Path) -> None:
    jp_game = _make_mv_project(tmp_path / "jp_game", game_title="勇者の冒険")

    def free_handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        return httpx.Response(200, json=[f"ID: {q}" for q in queries])

    jm = JobManager(transport=httpx.MockTransport(free_handler), keepalive_interval=0.05)
    app = create_app(port=18470, session_token="g1a-tok", job_manager=jm)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
        scan_resp = await client.post(
            "/api/scan", headers=HEADERS, json={"project_path": str(jp_game)}
        )
        assert scan_resp.status_code == 200
        scan_id = scan_resp.json()["scan_id"]
        assert jm._get_workspace(scan_id).work_dir == jp_game.resolve() / ".lokarpg"

        job_id = (
            await client.post(
                "/api/jobs", headers=HEADERS, json={"scan_id": scan_id, "mode": "free"}
            )
        ).json()["job_id"]

        async def _done() -> bool:
            return (await client.get(f"/api/jobs/{job_id}", headers=HEADERS)).json()[
                "status"
            ] == "completed"

        await async_wait_until(_done, timeout=10.0, interval=0.05)
        job = jm._get_job(job_id)
        ptr = json.loads((job.artifact_dir / "artifacts_current.json").read_text(encoding="utf-8"))
        # Internal revisioned filename stays stable.
        assert ptr["files"]["zip"] == "patch-id.r1.zip"

        dl = await client.get(f"/api/jobs/{job_id}/download/zip", headers=HEADERS)
        assert dl.status_code == 200
        cd = dl.headers.get("content-disposition", "")
        assert 'filename="lokarpg_patch_id.zip"' in cd
        assert "filename*=UTF-8''" in cd
        assert "%E5%8B%87%E8%80%85" in cd


@pytest.mark.node
def test_app_js_parses_content_disposition_filename_probe() -> None:
    node_bin = shutil.which("node")
    assert node_bin is not None
    app_js = REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "app.js"
    probe = r"""
const fs = require("fs");
const assert = require("assert");
const code = fs.readFileSync(process.argv[1], "utf8");

function makeEl(tag = "div", id = "") {
  const classes = new Set();
  const el = {
    tagName: String(tag).toUpperCase(),
    id,
    value: "",
    textContent: "",
    innerHTML: "",
    title: "",
    href: "",
    download: "",
    disabled: false,
    checked: false,
    dataset: {},
    children: [],
    options: [],
    style: {},
    classList: {
      add: (...c) => c.forEach((x) => classes.add(x)),
      remove: (...c) => c.forEach((x) => classes.delete(x)),
      contains: (c) => classes.has(c),
      toggle: (c, f) => {
        if (f === undefined) {
          if (classes.has(c)) classes.delete(c); else classes.add(c);
        } else if (f) classes.add(c); else classes.delete(c);
      },
    },
    addEventListener: () => {},
    removeEventListener: () => {},
    setAttribute: () => {},
    getAttribute: () => null,
    removeAttribute: () => {},
    appendChild: (c) => { el.children.push(c); return c; },
    remove: () => {},
    click: () => {},
    focus: () => {},
    querySelector: () => null,
    querySelectorAll: () => [],
    closest: () => null,
    replaceChildren: () => { el.children = []; },
    contains: () => false,
  };
  return el;
}

const byIdMap = new Map();
const doc = {
  body: makeEl("body"),
  documentElement: makeEl("html"),
  hidden: false,
  activeElement: null,
  getElementById: (id) => {
    if (!byIdMap.has(id)) byIdMap.set(id, makeEl("div", id));
    return byIdMap.get(id);
  },
  querySelector: () => null,
  querySelectorAll: () => [],
  createElement: (tag) => makeEl(tag),
  createTextNode: (t) => ({ textContent: t }),
  addEventListener: (ev, fn) => {
    if (ev === "DOMContentLoaded") doc._onReady = fn;
  },
};

const win = {
  location: { origin: "http://127.0.0.1:18470", pathname: "/", search: "", hash: "" },
  sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  matchMedia: () => ({ matches: false, addEventListener: () => {}, removeEventListener: () => {} }),
  addEventListener: () => {},
  removeEventListener: () => {},
  fetch: async () => ({ ok: true, json: async () => ({}), headers: { get: () => null } }),
  URL: { createObjectURL: () => "blob:test", revokeObjectURL: () => {} },
  setTimeout: () => 1,
  clearTimeout: () => {},
  setInterval: () => 1,
  clearInterval: () => {},
  requestAnimationFrame: (fn) => fn(),
  navigator: {},
};

const fn = new Function(
  "window", "document", "location", "navigator", "fetch", "URL",
  "sessionStorage", "localStorage", "AbortController", "FormData", "Blob",
  "BroadcastChannel",
  "setTimeout", "clearTimeout", "setInterval", "clearInterval", "requestAnimationFrame",
  "console", "globalThis",
  code
);
globalThis.window = win;
fn(
  win, doc, win.location, win.navigator, win.fetch, win.URL,
  win.sessionStorage, win.localStorage,
  class AbortController { constructor() { this.signal = {}; } abort() {} },
  class FormData { append() {} },
  class Blob {},
  undefined,
  win.setTimeout, win.clearTimeout, win.setInterval, win.clearInterval, win.requestAnimationFrame,
  console, globalThis
);
if (doc._onReady) doc._onReady();

const bridge = win.__LOKARPG_EDITOR_BRIDGE__;
assert(bridge && typeof bridge.parseContentDispositionFilename === "function",
  "parseContentDispositionFilename missing on bridge");
const parse = bridge.parseContentDispositionFilename;
assert.strictEqual(
  parse('attachment; filename="Moonlight_Tale_patch_id.zip"', "fallback.zip"),
  "Moonlight_Tale_patch_id.zip"
);
const jpHeader =
  "attachment; filename=\"lokarpg_patch_id.zip\"; " +
  "filename*=UTF-8''%E5%8B%87%E8%80%85%E3%81%AE%E5%86%92%E9%99%BA_patch_id.zip";
assert.strictEqual(parse(jpHeader, "fallback.zip"), "勇者の冒険_patch_id.zip");
assert.strictEqual(
  parse("attachment; filename*=utf-8''Hero%20Quest_patch_id.zip", "fallback.zip"),
  "Hero Quest_patch_id.zip"
);
assert.strictEqual(
  parse('attachment; filename="..\\evil\\ok_patch_id.zip"', "fallback.zip"),
  "ok_patch_id.zip"
);
assert.strictEqual(
  parse("attachment; filename*=UTF-8''%E0%A4%A", "fallback.zip"),
  "fallback.zip"
);
assert.strictEqual(parse(null, "fallback.zip"), "fallback.zip");
assert.strictEqual(parse("", "fallback.zip"), "fallback.zip");
"""
    proc = subprocess.run(
        [node_bin, "-e", probe, str(app_js)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
