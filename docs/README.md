# Documentation Index

Welcome to the `career-scout-mcp` (`v1.0.0`) documentation.

## Getting Started

- [Installation & Onboarding](getting-started/installation.md) — `uv tool`, `pip`, source install, GitHub release wheel verification, MCP client setup, and upgrades.
- [Practical Workflows](guides/workflows.md) — End-to-end guides for students/freshers, experienced developers, proactive monitoring, and offline privacy-focused workflows.

## Architecture & Guides

- [Architecture Overview](architecture/overview.md) — System boundaries, SQLite v10 storage, eligibility pipeline, and monitoring worker lifecycle.
- [Application Intelligence Guide](application-intelligence.md) — Resume evidence, readiness, diagnostics, tailoring, cover letters, interview kits, and outcome analytics.
- [Optional Semantic Search (`[semantic]`)](semantic.md) — Local CPU ONNX embeddings (`BAAI/bge-small-en-v1.5`), explicit model preparation, and limitations.
- [Resume Import & Privacy](resume-import-privacy.md) — MarkItDown PDF/DOCX bridge, PII redaction, and document security controls.

## Technical References

- [MCP Tools, Resources & Prompts](reference/mcp-tools.md) — Complete schema reference for all 33 tools, 3 static resources, 1 resource template, and 4 prompts.
- [CLI Reference](reference/cli.md) — All 9 CLI command groups (`monitor`, `searches`, `notifications`, `digest`, `intelligence`, `semantic`, `resume`, `apply`, `db`).
- [Configuration & Environment Variables](reference/configuration.md) — Every supported `CAREER_SCOUT_*` and `XDG_CACHE_HOME` setting.

## Operations, Security & Support

- [Privacy & Security Guide](operations/privacy-and-security.md) — Threat boundaries, SSRF pinning, export containment, `orjson` browser restriction, and backup limits.
- [Troubleshooting & Platform Support](operations/troubleshooting.md) — Verified platform matrix and fixes for common setup/runtime issues.
- [Security Policy](../SECURITY.md) — Responsible vulnerability disclosure.
- [Contributing Guide](../CONTRIBUTING.md) — Development setup, offline test gates, and semantic versioning.

## Evidence, Benchmarks & Audits

- [Benchmarks (`v1.0.0`)](benchmarks/v1.0.0-benchmark.md) & [60-Minute Soak Raw Data](benchmarks/v1.0.0-soak-60m.json)
- [Architecture Audit (`v1.0.0`)](audits/v1.0.0-architecture-audit.md)
- [Security Audit (`v1.0.0`)](audits/v1.0.0-security-audit.md)
- [Documentation Audit (`v1.0.0`)](validation/documentation-audit.md)
- Historical records: [Portal Recon](PORTAL-RECON.md), [Hardening v0.3.0](RELEASE-HARDENING-v0.3.0.md), [Benchmarks v0.4.0–v0.8.0](benchmarks/), [Progress Logs](V100-PROGRESS.md)
