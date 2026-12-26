# Security Policy

## Supported Versions

Security fixes are released on the latest minor version of **LokaRPG** (`lokarpg`).

| Version | Supported |
| ------- | --------- |
| `0.4.x` | Yes |
| `< 0.4` | No |

## Reporting a Vulnerability

Please **do not** report security vulnerabilities through public GitHub issues or pull requests.

Use **GitHub Security Advisories** (private vulnerability reporting):
https://github.com/isyanpcr/LokaRPG/security/advisories/new

Include as much of the following as practical:
- Affected version (`lokarpg --version`) and OS/Python version
- Component involved (Web UI/API, CLI, credential storage, rule overlay parser, shield/validator, etc.)
- Minimal reproduction steps using **100% SFW synthetic data** (no copyrighted game files or real API keys)
- Impact assessment and suggested remediation, if known

## Security Scope

Key security boundaries for LokaRPG include:
- Local Web UI binding (`127.0.0.1`), session token / CSRF / CORS checks, and path-traversal protection
- API key and secret handling (`keyring`, Pydantic `SecretStr`, `sanitize_error_text`). When the OS keyring backend is unavailable or fails, storage falls back to in-memory `session` mode (cleared when the server stops) and credential-write endpoints return `downgraded: true` so the Web UI displays an explicit warning.
- Custom `--glossary` / `--qa-rules` JSON/YAML parsing (alias-bomb limits, file-size limits, AST ReDoS checks)
- Regex safety in shielding, validation, QA, and post-editing pipelines
- Safe extraction and building of `<NamaGame>_patch_id.zip`, `review.xlsx`, and `patch-delta.json`

## Response Timeline

Maintainers aim to acknowledge private reports within **72 hours** and share a remediation plan once the issue is reproduced.
