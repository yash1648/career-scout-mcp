# Contributing to `career-scout-mcp`

Thank you for contributing to `career-scout-mcp`.

## Development Setup

```bash
git clone https://github.com/yash1648/career-scout-mcp.git
cd career-scout-mcp
uv sync --frozen --dev
uvx ruff check src tests
```

## Project Architecture

- `src/career_scout/server.py` — FastMCP stdio server (`33` tools, `3` resources, `1` template, `4` prompts).
- `src/career_scout/cli.py` — CLI entry point (`monitor`, `searches`, `notifications`, `digest`, `intelligence`, `semantic`, `resume`, `apply`, `db`).
- `src/career_scout/sqlite_store.py` — SQLite v10 (`WAL + FTS5`) persistence, migrations, and backup/restore.
- `src/career_scout/adapters/` — HTTP/RSS/ATS portal adapters and fail-closed optional browser adapters.
- `src/career_scout/rank.py`, `skills.py`, `dedup.py` — Deterministic matching, deduplication, and tiered eligibility ranking.
- `src/career_scout/market_intelligence.py`, `salary.py` — Skill demand, salary quartiles, company analytics, and snapshots.
- `src/career_scout/appintel/` — Resume evidence, readiness, diagnostics, tailoring, cover letters, interview kits, and bundles.
- `src/career_scout/semantic_*.py` — Optional local CPU ONNX retrieval (`[semantic]`).

## Testing

### Offline Regression Gate (Required)

```bash
TMP_HOME="$(mktemp -d)"
trap 'rm -rf "$TMP_HOME"' EXIT
HOME="$TMP_HOME" XDG_CACHE_HOME="$TMP_HOME/.cache" \
  PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 CAREER_SCOUT_DISABLE_BROWSER=1 \
  uv run python -m pytest -p asyncio -m "not e2e" -q
```

### Optional Integration Suites

- **Semantic (`[semantic]`)**: Run with `numpy`, `onnxruntime`, `tokenizers` installed and `CAREER_SCOUT_TEST_MODEL_DIR` pointing to prepared `BAAI/bge-small-en-v1.5` artifacts.
- **PDF/DOCX (`test_v080_document_security.py`)**: Requires `markitdown` on `PATH` or `CAREER_SCOUT_MARKITDOWN_PATH`.

## Coding & Security Conventions

- **Linting**: `uvx ruff check src tests` must pass with zero warnings.
- **Offline-First & Local-First**: Never require paid APIs, automatic model downloads, or external LLM services.
- **Security-Sensitive Changes**: Changes touching `net_security.py`, `verify.py`, `sqlite_store.py`, `_resolve_safe_output_dir`, or `appintel/bundle.py` require targeted regression tests and must preserve `trust_env=False`, IP pinning, and `0o600` atomic writes.
- **Never Commit Personal Data**: Use only synthetic resumes, synthetic profiles, and isolated temporary databases in tests and fixtures.

## Documentation Contributions

- Keep `docs/reference/mcp-tools.md`, `docs/reference/cli.md`, and `docs/reference/configuration.md` synchronized with `server.py` and `cli.py`.
- Verify all local Markdown links and run `git diff --check`.

## Pull Request Expectations

1. Keep changes focused and backward-compatible with existing MCP tool schemas and SQLite data.
2. Include regression tests for bug fixes.
3. Confirm `ruff check src tests` and the isolated offline `pytest` suite pass.

## Semantic Versioning Policy

`career-scout-mcp` follows [Semantic Versioning 2.0.0](https://semver.org/):
- **MAJOR**: Breaking changes to MCP tool schemas, CLI commands, or SQLite compatibility.
- **MINOR**: Backward-compatible features or additive SQLite migrations.
- **PATCH**: Bug fixes, security hardening, performance improvements, and documentation updates.
