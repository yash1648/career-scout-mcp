# Contributing to `career-scout-mcp`

## Development Setup

```bash
uv sync --frozen --dev
uvx ruff check src tests
```

## Offline Test Gate

All pull requests and commits must pass the isolated offline suite without network access or personal data:

```bash
TMP_HOME="$(mktemp -d)"
trap 'rm -rf "$TMP_HOME"' EXIT
HOME="$TMP_HOME" XDG_CACHE_HOME="$TMP_HOME/.cache" \
  PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 CAREER_SCOUT_DISABLE_BROWSER=1 \
  uv run python -m pytest -p asyncio -m "not e2e" -q
```

## Semantic Versioning Policy

`career-scout-mcp` follows [Semantic Versioning 2.0.0](https://semver.org/):
- **MAJOR**: Breaking changes to MCP tool names/schemas, CLI commands, or SQLite compatibility.
- **MINOR**: Backward-compatible features, additive SQLite migrations, or new optional capabilities.
- **PATCH**: Bug fixes, security hardening, performance improvements, and documentation updates.
