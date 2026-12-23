
<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/hero-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/hero-light.svg">
  <img alt="career-scout-mcp — Your local-first career intelligence engine" src="docs/assets/hero-light.svg" width="880">
</picture>

<h3>Your local-first career intelligence engine.</h3>

<p>
  Discover opportunities, understand the job market, prepare stronger applications, and monitor your career journey through a single Model Context Protocol server.
</p>

<p>
  <a href="https://github.com/yash1648/career-scout-mcp/releases/tag/v1.0.0">
    <img src="https://img.shields.io/github/v/release/yash1648/career-scout-mcp?label=release&amp;color=0D9488" alt="GitHub Release">
  </a>
  <a href="https://github.com/yash1648/career-scout-mcp/actions/workflows/ci.yml">
    <img src="https://img.shields.io/github/actions/workflow/status/yash1648/career-scout-mcp/ci.yml?branch=main&amp;label=CI" alt="CI Status">
  </a>
  <a href="pyproject.toml">
    <img src="https://img.shields.io/badge/python-%3E%3D3.11-3776AB" alt="Python 3.11+">
  </a>
  <a href="LICENSE">
    <img src="https://img.shields.io/badge/license-MIT-blue" alt="MIT License">
  </a>
  <a href="docs/reference/mcp-tools.md">
    <img src="https://img.shields.io/badge/MCP-33%20tools-0F766E" alt="33 MCP Tools">
  </a>
  <a href="docs/operations/privacy-and-security.md">
    <img src="https://img.shields.io/badge/architecture-local--first-1E293B" alt="Local-First Architecture">
  </a>
  <a href="https://m8ven.ai/mcp/yash1648-career-scout-mcp-s9m7zf?s=readme">
    <img src="https://m8ven.ai/badge/mcp/yash1648-career-scout-mcp-s9m7zf?variant=verified&amp;v=fcaba23b27f5c8b899cbdff26c8e736f" alt="M8ven Verified">
  </a>
</p>

<p>
  <a href="#quick-start">Quick Start</a> •
  <a href="docs/README.md">Documentation</a> •
  <a href="docs/reference/mcp-tools.md">MCP Reference</a> •
  <a href="docs/reference/cli.md">CLI Reference</a> •
  <a href="docs/guides/workflows.md">Workflows</a> •
  <a href="docs/operations/privacy-and-security.md">Privacy &amp; Security</a>
</p>

</div>

---


## What is `career-scout-mcp`?

`career-scout-mcp` is a local-first Model Context Protocol (MCP) server and CLI that turns job discovery, eligibility filtering, market analytics, and application preparation into a structured, reproducible workflow on your own machine—with **zero mandatory paid APIs or ML dependencies**.

## Why `career-scout-mcp`?

- **Local-First Persistence**: Stores jobs, lifecycle history, applications, and resume evidence in a single `0o600` SQLite v10 (`WAL + FTS5`) database with consistent `db backup` and `db restore`.
- **Honest Eligibility & Verification**: Separates `recommended`, `review_required`, and `excluded` postings—hard experience, location, and closure rules are never overridden by ranking or semantic scores.
- **No Unsolicited Background Loops**: The MCP stdio server stays lightweight; persistent monitoring (`MonitoringWorker`) runs only when explicitly invoked via the CLI.
- **Grounded Application Intelligence**: Every requirement match, tailoring suggestion, cover letter draft, and interview prompt cites extracted or user-confirmed resume evidence rather than fabricating qualifications.

## Quick Start

Install the `v1.0.0` release wheel with [`uv`](https://docs.astral.sh/uv/) (recommended) or `pip`:

```bash
uv tool install "https://github.com/yash1648/career-scout-mcp/releases/download/v1.0.0/career_scout_mcp-1.0.0-py3-none-any.whl"
career-scout-mcp --help
```

> Upgrading an existing installation? Back up your database first:
> `career-scout-mcp db backup ~/career_scout_backup.db`

### MCP Client Configuration

Add `career-scout-mcp` to your MCP client's stdio server configuration:

```json
{
  "mcpServers": {
    "career-scout": {
      "command": "career-scout-mcp",
      "args": []
    }
  }
}
```

See [Installation & Onboarding](docs/getting-started/installation.md) for `pip`, source installs, checksum verification (`SHA256SUMS.txt`), `PATH` troubleshooting, and optional extras.

## Core Capabilities

| Capability | Summary | Guide / Reference |
|---|---|---|
| **Intelligent Job Discovery** | Public HTTP/RSS portals, 9 direct ATS providers, incremental sync, deduplication, and tiered eligibility ranking. | [MCP Reference](docs/reference/mcp-tools.md#discovery-ranking--verification) |
| **Career Management** | Multi-profile management, application lifecycle tracking, follow-ups, skill-gap analysis, and CSV/Markdown exports. | [MCP Reference](docs/reference/mcp-tools.md#career-management--bundles) |
| **Proactive Career Agent** | Saved searches, foreground `MonitoringWorker`, atomic leases, deduplicated notification outbox, and digests. | [CLI Reference](docs/reference/cli.md#monitor--persistent-monitoring-worker) |
| **Market Intelligence** | Canonical skill demand, salary quartiles (`q1`/`median`/`q3`/`iqr`), company hiring analytics, and historical snapshots. | [Benchmarks](docs/benchmarks/v1.0.0-benchmark.md) |
| **Semantic Intelligence *(Experimental)*** | Opt-in local CPU ONNX (`BAAI/bge-small-en-v1.5`) retrieval, hybrid search, and similar-job discovery. | [Semantic Guide](docs/semantic.md) |
| **Application Intelligence** | PII-redacted resume evidence, readiness analysis, diagnostics, tailoring, cover letters, interview kits, and ZIP bundles. | [AppIntel Guide](docs/application-intelligence.md) |

## Example Workflows

Ask your MCP client:

> *"Find software engineering internships suitable for a final-year computer science student in India. Exclude positions with incompatible experience requirements and separate confirmed matches from opportunities requiring eligibility review."*

Explore full step-by-step examples for students, experienced developers, proactive monitoring, and strict offline usage in [Practical Workflows](docs/guides/workflows.md).

## Architecture

![career-scout-mcp system boundaries](docs/assets/architecture.svg)

Read the full [Architecture Overview](docs/architecture/overview.md) for details on SQLite v10 storage, connection-time SSRF pinning, and worker lease fencing.

## Performance

Measured on Linux `x86_64` (Python `3.11.16`) over synthetic corpora (see [v1.0.0 Benchmarks](docs/benchmarks/v1.0.0-benchmark.md) and [v0.8.0 Benchmarks](docs/benchmarks/v0.8.0-benchmark.md) for methodology and limitations):

| Workload | Measured | Release / Scope |
|---|---:|---|
| 50K job ingestion / FTS5 search / peak RSS | `11.18 s` / `105.40 ms` / `168.0 MiB` | `v1.0.0` (base mode) |
| 10K skill demand / career insights / company intelligence | `448.2 ms` / `492.2 ms` / `310.0 ms` | `v1.0.0` (cached features) |
| 60-minute actual-runtime `MonitoringWorker` soak | `3605.0 s`, `0.0286%` avg CPU, `~40 MiB` RSS | `v1.0.0` (`0` duplicate alerts) |
| Warm semantic / hybrid search (`[semantic]`) | `152 ms` / `214 ms` | `v0.8.0` (experimental ONNX) |
| Resume ingest / fit analysis / bundle / semantic match | `19.78 ms` / `36.65 ms` / `13.33 ms` / `80.38 ms` | `v0.8.0` (`appintel`) |

## Privacy, Security & Optional Functionality

- **Local-First & Private**: Candidate profiles, resumes, and application records stay in local `0o600` SQLite/files; candidate embeddings are never persisted to `job_embeddings`.
- **Network & Export Hardening**: Connection-time IP pinning (`net_security.py`), `trust_env=False`, hardened `lxml` XML parsing, formula-safe CSV exports, and `_resolve_safe_output_dir` containment.
- **Browser Restriction**: Optional `[browser]` execution fails closed when transitive `orjson <= 3.13.0` (`PYSEC-2026-4403..4406`) is installed.
- **Boundaries & Limitations**: External MCP-client prompt injection cannot be fully prevented server-side; heuristic readiness is not a hiring or ATS probability; no automatic application submissions.

See [Privacy & Security Guide](docs/operations/privacy-and-security.md) and [SECURITY.md](SECURITY.md).

## Documentation Index

- **[docs/README.md](docs/README.md)** — Central index of guides, references, architecture, troubleshooting, benchmarks, and audits.
- **[MCP Reference](docs/reference/mcp-tools.md)** | **[CLI Reference](docs/reference/cli.md)** | **[Configuration](docs/reference/configuration.md)** | **[Troubleshooting](docs/operations/troubleshooting.md)**

## Platform Support

| Platform | Status | Notes |
|---|---|---|
| Linux `x86_64`, Python `3.11.16` | **Verified** | Offline suite (`450 passed`), `[semantic]` actual-model suite (`19 passed`), and 60m soak verified. |
| Linux, Python `3.12+` | **Declared / Unverified** | `requires-python = ">=3.11"`; not tested in local CI. |
| macOS / Windows | **Unverified** | Not tested on macOS or Windows. |

## Contributing & License

Contributions are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md), [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md), and [SUPPORT.md](SUPPORT.md).

Licensed under the [MIT License](LICENSE).
