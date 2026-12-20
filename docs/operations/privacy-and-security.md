# Privacy & Security Guide

## Local vs External Operations

- **Strictly Local**: SQLite storage (`0o600`), FTS5 search, `local_only=True` search, market/salary/company intelligence, resume evidence parsing, application readiness, tailoring, cover letters, interview kits, ZIP bundles, backups, and offline ONNX inference.
- **External Network Requests**: Only explicit live portal/ATS discovery (`search_jobs` with `local_only=False`, `find_jobs_for_resume`, `verify_jobs_tool`, `get_job_details`, `discover_ats_boards`), and explicit one-time `semantic prepare-model` downloads.

## Candidate Data, Retention & Deletion

- **PII Redaction**: `appintel` redacts email addresses, phone numbers, and street-like contact headers before storing resume evidence.
- **Permissions**: Cache directories are created `0o700`; `career_scout.db`, backups, exports, and ZIP bundles are written with `0o600` permissions via atomic temp-file + `os.replace`.
- **Deletion & Retention**: `manage_resume_versions(action="remove", confirm=True)` and `remove-preparation` require explicit confirmation. **Limitation**: SQLite `DELETE`, WAL files, and backups cannot guarantee cryptographic erasure from underlying storage devices.

## Network, Document & Export Protections

- **SSRF & DNS Rebinding**: `net_security.py` enforces `trust_env=False`, connection-time IP validation (rejecting loopback, RFC1918, link-local, multicast, reserved, and IPv4-mapped IPv6), and numeric IP pinning preserving original TLS SNI and `Host` verification. `verify.py` validates redirects hop-by-hop (max 5 hops).
- **XML & HTML Hardening**: `ats_discovery.py`, `python_org_rss.py`, `ats_boards.py`, and `weworkremotely.py` use `lxml.etree.XMLParser(resolve_entities=False, no_network=True, dtd_validation=False, load_dtd=False)` and reject `<!DOCTYPE`/`<!ENTITY`.
- **Export & Bundle Containment**: All MCP export/bundle tools route through `_resolve_safe_output_dir`, rejecting symlinks and paths outside `CAREER_SCOUT_EXPORT_DIR` / `CAREER_SCOUT_BUNDLE_DIR` / `cache_root`. CSV exports neutralize leading formula prefixes (`=`, `+`, `-`, `@`, whitespace/control, full-width equivalents).

## Semantic Inference & MCP Client Boundaries

- **Non-Persistence**: Candidate query/resume embeddings are computed in memory and **never** written to `job_embeddings`.
- **Prompt Injection Boundary**: External job descriptions are stripped of control characters and length-capped before returning to MCP clients, but prompt injection inside untrusted job text cannot be fully prevented against external MCP clients.

## Optional `[browser]` Restriction (`orjson <= 3.13.0`)

`pip-audit` identified `PYSEC-2026-4403..4406` in `orjson==3.13.0` (a transitive dependency of `scrapling` in `[browser]`, with no upstream fix available). `adapters/scrapling.py:_assert_browser_dependency_safe` **fails closed**, disabling `[browser]` execution whenever `orjson` `3.8.4..3.13.0` is installed until `orjson > 3.13.0` is available. Base and dev dependencies have 0 known vulnerabilities as of `v1.0.0` (`uv.lock`).
