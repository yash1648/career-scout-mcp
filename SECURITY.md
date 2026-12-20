# Security Policy

## Reporting a Vulnerability

Please report security issues privately to the repository maintainer (`yashbagal623@gmail.com`) or via GitHub Security Advisories rather than opening a public issue. Include reproduction steps, affected version, and impact.

## Security Boundaries & Guarantees

- **Local-First**: Job caches, candidate profiles, resume evidence, and application records stay in local SQLite (`0o600`) and cache directories (`0o700`). No external LLM or paid APIs are required.
- **Network / SSRF**: HTTP fetches enforce connection-time IP validation and numeric IP pinning (`net_security.py`) with `trust_env=False` and manual redirect validation (`verify.py`). Optional `[browser]` subprocesses are disabled by default and require external egress controls if enabled.
- **Untrusted Content**: External job descriptions are sanitized for control characters and capped before MCP output, though prompt injection inside untrusted job text cannot be fully prevented against external MCP clients.
- **Exports & Archives**: Output directories are constrained to `CAREER_SCOUT_EXPORT_DIR` / `CAREER_SCOUT_BUNDLE_DIR` / `cache_root`, symlinks are refused, and CSV cells neutralize formula prefixes.
