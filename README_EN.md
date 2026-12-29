<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/isyanpcr/LokaRPG/main/docs/assets/lokarpg_horizontal_dark.png" />
    <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/isyanpcr/LokaRPG/main/docs/assets/lokarpg_horizontal_light.png" />
    <img alt="LokaRPG" src="https://raw.githubusercontent.com/isyanpcr/LokaRPG/main/docs/assets/lokarpg_horizontal_light.png" width="420" />
  </picture>
</p>

<div align="center">

[Bahasa Indonesia](README.md) | **English**

RPG Maker MV & MZ (`EN/JP → ID`) game localization toolkit that keeps event logic intact and prevents overflowing text boxes.

<a href="https://pypi.org/project/lokarpg/"><img src="https://img.shields.io/pypi/v/lokarpg?color=16A34A&label=PyPI&logo=pypi&logoColor=white" alt="PyPI" /></a>
<a href="https://github.com/isyanpcr/LokaRPG/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/isyanpcr/LokaRPG/ci.yml?branch=main&label=CI" alt="CI" height="20" /></a>
<img src="https://img.shields.io/badge/Python-3.11--3.14-3776AB?logo=python&logoColor=white" alt="Python 3.11-3.14" />
<a href="https://github.com/isyanpcr/LokaRPG/blob/main/LICENSE"><img src="https://img.shields.io/badge/License-MIT-15803D" alt="License: MIT" /></a>
<a href="https://www.bestpractices.dev/projects/17939"><img src="https://www.bestpractices.dev/projects/17939/badge" alt="OpenSSF Best Practices" /></a>

[Features](#why-lokarpg) · [Usage](#usage) · [Preview](#web-ui-preview) · [Installation](#installation) · [Engines](#supported-engines--formats) · [Benchmarks](#benchmarks) · [Roadmap](#roadmap)

</div>

## Why LokaRPG?

- **Safe for event logic and save files:** escape codes, variables, actor names, choice branches, and `MapInfos.json` are shielded from accidental edits, with **Save-Safe** locking for original `401`/`405` command slots.
- **No clipped dialogue boxes:** measures real font pixel widths and wraps long dialogue into 4-line RPG Maker MV/MZ pages, plus a **JoiPlay**-safe margin profile (`--layout-profile joiplay-safe`).
- **Natural Indonesian & strict QA:** post-editing fixes pronouns, stiff calques, spacing, and punctuation, paired with deterministic QA checks, selective auto-repair, and custom glossaries/rules (`--glossary`, `--qa-rules`).
- **Flexible (`$0` to local AI):** run Free Mode (Google Web or Chrome/Edge on-device), Hybrid Mode, cloud/OpenAI-compatible AI, or local Ollama.
- **Local Web UI & ecosystem integrations:** click-driven browser UI with a 2-panel post-translation editor, **WYSIWYG** dialogue simulator, **MCP** read-only stdio server (`lokarpg[mcp]`), Gettext **`.po`** round-trip (`polib`), and in-game **`LokaRPG_QAReporter.js`** (`F7` screenshot + dialogue context capture).

## Web UI Preview

<p align="center">
  <img src="docs/previews/lokarpg_demo.gif" alt="LokaRPG Web UI Demo" width="760" />
</p>

| Light Theme | Dark Theme |
|---|---|
| <img src="docs/previews/01_pilih_game_light.png" alt="Select Game (Light Theme)" width="100%" /> | <img src="docs/previews/05_pilih_game_dark.png" alt="Select Game (Dark Theme)" width="100%" /> |

| Before (`EN` / `JP`) | After (`ID`, escape-safe & 4-line wrapped) |
|---|---|
| `\C[6]Elder Rowan:\C[0] You hold \N[1]'s ancient crest. Bring \V[12] sunstones before nightfall.` | `\C[6]Tetua Rowan:\C[0] Kamu memegang lambang kuno milik \N[1]. Bawa \V[12] batu surya sebelum senja.` |
| `Shopkeeper: Welcome to \C[1]Dawnforge\C[0]! Gold: \G. Need herbs for \N[1]?` | `Penjaga Toko: Selamat datang di \C[1]FajarTempa\C[0]! Emas: \G. Butuh ramuan untuk \N[1]?` |
| `%1は沈黙している…` | `%1 sedang terdiam...` |

## Installation

> **Quick prerequisites:**
> - **Python:** `3.11` to `3.14` (required for PyPI and source installs; bundled inside the portable Windows ZIP).
> - **Disk space:** `~1 GB` for standard LokaRPG, or `10-15 GB` when adding Ollama plus a local model.
> - **Network:** Initial install, Google Web, and cloud AI require internet access. **100% offline** translation is available with Chrome/Edge on-device or local Ollama after downloading the model.

### 1. Portable Windows ZIP (No Terminal Needed)

1. Download **`LokaRPG-windows-portable.zip`** from [GitHub Releases](https://github.com/isyanpcr/LokaRPG/releases) or [itch.io LokaRPG](https://isyanpcr.itch.io/lokarpg).
2. If Windows **SmartScreen** blocks the archive, right-click the ZIP (or `LokaRPG.cmd`) → **Properties** → check **Unblock** → **Apply** → **OK**.
3. Extract the entire archive into a writable folder (e.g., `Documents\LokaRPG`).
4. Double-click **`LokaRPG.cmd`**. It automatically scans for a free localhost port starting at `18470` and opens the Web UI in your browser.

### 2. Via PyPI (Windows, macOS, Linux)

```bash
pip install lokarpg
pip install "lokarpg[mcp]"      # optional read-only MCP stdio server (mcp>=2,<3)
pip install "lokarpg[bench]"    # optional LokaBench-ID Lite chrF++ runner (sacrebleu)

# Run Web UI locally
lokarpg web

# Alternative without permanent install (requires uv)
uvx lokarpg web

# Upgrade to the latest release
pip install -U lokarpg
```

### 3. From Source (Developers / Contributors)

```bash
git clone https://github.com/isyanpcr/LokaRPG.git
cd LokaRPG
```

- **Windows:** double-click or run [`run.bat`](https://github.com/isyanpcr/LokaRPG/blob/main/run.bat).
- **Linux / macOS:**

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
lokarpg web
```

## Usage

> **Connection note:** Free Mode (Google Web) and cloud AI require internet access. For a **100% offline** workflow after model download, use Chrome/Edge on-device or [Offline Mode (Ollama)](#offline-mode-ollama).

### Quick Web UI Flow

1. Run `lokarpg web` (or `LokaRPG.cmd` / `run.bat`). The server opens `http://127.0.0.1:18470` (or the next free port `18471+`).
2. Pick your RPG Maker MV or MZ game folder and click scan.
3. Choose a translation mode (Free, Hybrid, Cloud AI, or Ollama), source language (`auto`, `en`, `ja`), layout profile (`default` / `joiplay-safe`), **Save-Safe** option, and tone register.
4. Review lines in the **2-panel editor** with the **WYSIWYG** simulator, then export `<GameName>_patch_id.zip`, `review.xlsx`, `.po`, or `patch-delta.json`.

### Choosing a Translation Mode

| Mode | Cost | Network | Best For |
|---|---|---|---|
| **Free Google Web** | `$0` | Requires internet | Quick runs without an API key |
| **Free Chrome/Edge On-Device** | `$0` | **100% offline** after model pull | Chrome 138+ / Edge 148+, no `429` limits |
| **Hybrid / Cloud AI** | Free tier / BYOK | Requires internet | Most natural dialogue at low cost (Gemini, OpenRouter, DeepSeek, Groq, OpenAI-compat) |
| **Local AI (Ollama / LM Studio)** | `$0` | **100% offline** after model pull | Full local privacy with no API quotas |

### Applying Patch to Your Game

1. **Back up** your game's `data/` (MZ) or `www/data/` (MV) folder before overwriting any files.
2. Extract `<GameName>_patch_id.zip` into the game root folder (where the game executable lives).
3. To share community translations without redistributing game developer assets, share **`patch-delta.json`** so others can apply it via `lokarpg apply-delta`.

### CLI Highlights (`lokarpg` / `mv-id`)

<details>
<summary>Show CLI command examples (<code>lokarpg</code> / alias <code>mv-id</code>)</summary>

```bash
# Scan project and estimate cost
lokarpg scan "<game_dir>" --provider gemini

# Translate with Free Mode, Hybrid Mode (glossary, QA rules, Save-Safe, JoiPlay-safe), or Native Batch API
lokarpg translate "<game_dir>" --mode free --register santai
lokarpg translate "<game_dir>" --source ja --mode hybrid --provider gemini --glossary glossary.yaml --qa-rules qa_rules.yaml --save-safe --layout-profile joiplay-safe
lokarpg translate "<game_dir>" --mode ai --provider gemini --batch-api

# Export patch ZIP, community delta, Excel review, and Gettext .po
lokarpg export "<game_dir>" --zip out/Game_patch_id.zip --delta out/patch-delta.json --xlsx out/review.xlsx --collapsed-review --po out/game_id.po

# Import edited Gettext .po from Poedit / Weblate / Crowdin
lokarpg import-po "<game_dir>" out/game_id.po

# Run the read-only MCP stdio server (or entry point lokarpg-mcp)
lokarpg mcp
lokarpg-mcp

# Apply patch-delta.json to a newer game version
lokarpg apply-delta "<game_v1_1>" out/patch-delta.json --out out/patch-v1_1.zip
```

</details>

### Offline Mode (Ollama)

1. Install Ollama from [ollama.com/download](https://ollama.com/download).
2. Pull a model once while online:
   ```bash
   ollama pull gemma4:12b
   # or a lighter model:
   ollama pull qwen3:8b
   ```
3. Select **Ollama** in the Web UI or run `lokarpg translate "<game_dir>" --mode ai --provider ollama --model gemma4:12b`.

- **Disk estimate:** `~1 GB` for standard LokaRPG, or `10-15 GB` when adding Ollama plus a local model.

## Supported Engines & Formats

- **RPG Maker MV (`www/data/`):** full `EN/JP → ID`, escape/ruby tags, `YEP_*`, `MOG_*`, `MPP_ChoiceEX`, `MPP_MessageEX`, `System.json`, and `BATTLE_LOG`.
- **RPG Maker MZ (`data/`):** `EN/JP → ID`, `VisuMZ_*`, `101[4]` speakerName, `System.json → advanced`, `BATTLE_LOG`, `${...}` shielding, and safe plugin command `357` handling (editor parameter comments `657` stay skipped).
- **Interop formats:** `<GameName>_patch_id.zip`, `patch-delta.json`, `review.xlsx`, **Gettext `.po`** (`polib`), **Hendrix CSV** (`utf-8-sig` fallback), and **MTool JSON**.
- **QA & Tooling:** **`LokaRPG_QAReporter.js`** (`F7` capture writing PNG + JSON to `./qa_reports/` on NW.js, or local PNG download + text-only GitHub Issue link on JoiPlay/browser), read-only **MCP** server (`MCPServer`), and **LokaBench-ID Lite** (`chrF++`).
- **VX Ace / XP:** planned on the `v1.0` roadmap.

## Benchmarks

Summary of **`LokaRPG v0.4.0`** (`80` MIT-safe synthetic units, `gemini-3.5-flash-lite` Free tier, cold cache):

| Pipeline | Coverage | Escape | Layout 4-Line | `chrF` | Blind Judge |
|---|---:|---:|---:|---:|---:|
| **`LokaRPG v0.4.0` (Free Mode)** | **100.0%** | **100.0%** | **100.0%** | 75.28 | 4.62 / 5.0 |
| **`LokaRPG v0.4.0` (Hybrid Mode)** | **100.0%** | **100.0%** | **100.0%** | **77.80** | **4.70 / 5.0** |
| **`LokaRPG v0.4.0` (Full AI Mode)** | **100.0%** | **100.0%** | **100.0%** | 74.87 | 4.43 / 5.0 |
| Raw Gemini (no Shield/Layout/QA) | 100.0% | 100.0% | 27.5% | 75.79 | 4.67 / 5.0 |

See [`benchmarks/REPORT.md`](https://github.com/isyanpcr/LokaRPG/blob/main/benchmarks/REPORT.md) for full details and anonymized real-game RPG Maker MZ results (`Game-A`, `975` units). LokaRPG `v0.4.8` also includes **LokaBench-ID Lite** (`40` EN/JA→ID items scored with `sacrebleu` `chrF++` and QA pass rate).

## Roadmap

- [x] **`v0.2`:** RPG Maker MV (`EN → ID`), Free & AI modes, local Web UI, 4-line layout, QA.
- [x] **`v0.3`:** RPG Maker MZ, Hybrid mode, local Ollama, Pause/Resume, telemetry.
- [x] **`v0.4.7`:** Chrome on-device, 2-panel editor with reject-AI-repair, parallel `JP → ID` Hybrid/auto-repair, Hendrix CSV `utf-8-sig` fallback, Python `3.14`.
- [x] **`v0.4.8`:** Portable Windows ZIP (`LokaRPG-windows-portable.zip` + `LokaRPG.cmd` auto-port `18470+`), **JoiPlay-Safe** & **Save-Safe**, **WYSIWYG** simulator, read-only **MCP** server (`lokarpg[mcp]`), Gettext **`.po`** (`polib`), **`LokaRPG_QAReporter.js`**, **LokaBench-ID Lite** (`chrF++`), and security/CI hardening.
- [x] **`v0.4.9` (Current):** Real-time Web UI Activity Log with local-path redaction, editor draft/tab-sync & epoch concurrency guards, deterministic Batch API v2 & timeout-safe `AsyncCacheWriter`, linear `O(n)` JS/layout/QA `EN/JP → ID` hardening, and tighter CI/packaging gates.
- [ ] **`v0.5`:** Expanded `JP → ID` coverage and `ZH → ID`.
- [ ] **`v1.0`:** Cross-family RPG Maker (`EN / JP / ZH → ID`).

Full history: [`CHANGELOG.md`](https://github.com/isyanpcr/LokaRPG/blob/main/CHANGELOG.md).

## Security, Verification & License

<details>
<summary>Developer verification commands</summary>

```bash
pytest -q
ruff check .
ruff format --check .
node --check src/lokarpg/web/static/app.js
node --check src/lokarpg/web/static/editor.js
node --check src/lokarpg/web/static/vendor/tanstack-virtual-core.js
node --check src/lokarpg/data/plugins/LokaRPG_QAReporter.js
```

</details>

Report security issues via [`SECURITY.md`](https://github.com/isyanpcr/LokaRPG/blob/main/SECURITY.md). Repository: [github.com/isyanpcr/LokaRPG](https://github.com/isyanpcr/LokaRPG).

Released under the [MIT License](https://github.com/isyanpcr/LokaRPG/blob/main/LICENSE). Do not redistribute `<GameName>_patch_id.zip` or original game `data/*.json` files; share community translations using `patch-delta.json`.
