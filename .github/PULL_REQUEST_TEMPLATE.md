<!-- Pull Request descriptions may be written in English or Bahasa Indonesia. -->

## Summary
<!-- Briefly describe what this PR changes and why. -->

## Linked Issue
Closes #

## Type of Change
<!-- Ensure your PR title follows Conventional Commits for Release Please (e.g. `fix: ...`, `feat: ...`). -->
- [ ] `fix:` Bug fix (non-breaking)
- [ ] `feat:` New feature (non-breaking)
- [ ] `docs:` Documentation update
- [ ] `refactor:` / `chore:` / `test:` Code cleanup, tooling, or tests

## Testing & Verification
- [ ] `pytest -v`
- [ ] `ruff check src tests scripts/spike_roundtrip.py benchmarks/`
- [ ] `ruff check --select E501 src tests scripts/spike_roundtrip.py benchmarks/`
- [ ] `ruff format --check .`
- [ ] `node --check src/lokarpg/web/static/app.js`
- [ ] `node --check src/lokarpg/web/static/editor.js`
- [ ] Added or updated unit tests in `tests/` for the bug fix or feature

## Safety & Repository Rules
- [ ] RPG Maker MV/MZ escape codes, Japanese ruby tags/escape codes, nameboxes, choices, `MapInfos`, and 4-line dialogue wrapping remain intact
- [ ] No copyrighted game assets, commercial game names, or non-synthetic excerpts included
- [ ] 100% SFW examples and fixtures only
- [ ] No API keys, credentials, or session tokens exposed in code, logs, or tests
