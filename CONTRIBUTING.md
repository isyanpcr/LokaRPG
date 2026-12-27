# Contributing to LokaRPG

Thank you for your interest in contributing to **LokaRPG** (`lokarpg`), an English/Japanese-to-Indonesian localization tool for RPG Maker MV and MZ games.

## 1. Welcome & Language

We warmly welcome both Indonesian and international contributors!  
You may write **Issues**, **Discussions**, and **Pull Requests** in either **English** or **Bahasa Indonesia**—whichever is clearest for you.

## 2. Quickstart Development Setup

**Prerequisites:**
- **Python 3.11+** (tested on 3.11, 3.12, 3.13, and 3.14)
- **Git**
- **Node.js** (for checking Web UI JavaScript syntax)

Create a virtual environment and install LokaRPG in editable mode with dev dependencies:

```powershell
# Windows (PowerShell)
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
lokarpg --version
```

```bash
# Linux / macOS
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
lokarpg --version
```

## 3. Running Checks Locally

Run all checks before opening a Pull Request (matching `.github/workflows/ci.yml` and `AGENTS.md`):

```bash
pytest -v
ruff check .
ruff format --check .
node --check src/lokarpg/web/static/app.js
node --check src/lokarpg/web/static/editor.js
node --check src/lokarpg/web/static/vendor/tanstack-virtual-core.js
node --check src/lokarpg/data/plugins/LokaRPG_QAReporter.js
```

## 4. Commit & PR Title Convention (Conventional Commits)

This repository uses **[Conventional Commits](https://www.conventionalcommits.org/)** and **Release Please** to automate versioning and changelog generation, so PR titles and commit prefixes directly control version bumps:

- `fix:` — Bug fix (triggers a **patch** version bump)
- `feat:` — New feature (triggers a **minor** version bump)
- `docs:` — Documentation-only changes
- `test:` — Adding or updating tests
- `refactor:` — Code restructuring without changing external behavior
- `chore:` — Maintenance, build, or tooling updates

Examples: `fix(shield): preserve hex color codes in free_html`, `feat(cli): support loose data folders`.

## 5. Technical & Safety Rules (Zero Tolerance)

All contributions must adhere to these repository standards (see `AGENTS.md` for full details):

- **RPG Maker MV/MZ Logic Integrity:** Changes to `shield.py`, `validator.py`, `logic_scanner.py`, `src/lokarpg/l10n/en_id/postedit.py`, and `parser.py` must preserve RPG Maker MV/MZ escape codes (`\C[n]`, `\N[n]`, `\V[n]`, `\fi`, `\fr`, etc.), Japanese ruby tags/escape codes, nameboxes, MZ `101[4]` `speakerName`, `357` plugin command protection, dialogue choices, and `MapInfos`. Changes in `layout.py` must preserve 4-line RPG Maker MV/MZ dialogue wrapping.
- **Minimal Edit Scope & Regression Tests:** Keep edits scoped to the issue and always add unit tests under `tests/` for every bug fix or new feature. Keep line lengths `<= 100` characters (`pyproject.toml`).
- **No Copyrighted Game Files or Commercial Titles:** Never commit or paste assets, scripts, dialogue, or commercial game titles. Always use 100% synthetic SFW fixtures (such as `"Aldric"`, `"Silverbrook Village"`, and `"Red Potion"`).
- **100% SFW:** All examples, tests, issues, and PR descriptions must be strictly safe for work.
- **No Secrets or API Keys:** Never hardcode credentials or expose API keys/tokens in code, logs, tests, or issues; always use `keyring`, `SecretStr`, or `sanitize_error_text`.

## 6. Automated Releases & PyPI Publishing

- Set the repository secret `RELEASE_PLEASE_TOKEN` (fine-grained PAT or GitHub App token with `contents: write` and `pull-requests: write`) so GitHub Releases created by `release-please.yml` trigger `publish.yml` (`on: release: [published]`).
- If `RELEASE_PLEASE_TOKEN` is unset, `release-please.yml` emits a warning and falls back to `GITHUB_TOKEN`, which will not trigger `publish.yml`.
- Manual fallback: trigger **Publish to PyPI** via `workflow_dispatch` on the release tag `refs/tags/vX.Y.Z`.

## 7. Need Help?

- Ask questions or share ideas in [GitHub Discussions](https://github.com/isyanpcr/LokaRPG/discussions).
- Review repository-specific technical guidelines in [`AGENTS.md`](AGENTS.md).
