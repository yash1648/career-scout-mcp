# Documentation Audit & Validation (`v1.0.0`)

## Inventory Classification

- **User-Facing Landing & Community**: `README.md`, `CHANGELOG.md`, `CONTRIBUTING.md`, `SECURITY.md`, `CODE_OF_CONDUCT.md`, `SUPPORT.md`, `.github/ISSUE_TEMPLATE/*.yml`, `.github/PULL_REQUEST_TEMPLATE.md`
- **Documentation Index & Visual Assets**: `docs/README.md`, `docs/assets/{logo.svg,hero-light.svg,hero-dark.svg,architecture.svg}`
- **Guides & References**: `docs/getting-started/installation.md`, `docs/guides/workflows.md`, `docs/architecture/overview.md`, `docs/reference/{mcp-tools.md,cli.md,configuration.md}`, `docs/operations/{privacy-and-security.md,troubleshooting.md}`, `docs/application-intelligence.md`, `docs/semantic.md`, `docs/resume-import-privacy.md`
- **Preserved Historical Evidence & Audits**: `docs/PORTAL-RECON.md`, `docs/RELEASE-HARDENING-v0.3.0.md`, `docs/audits/v1.0.0-{architecture,security}-audit.md`, `docs/benchmarks/v0.4.0..v1.0.0-*`, `docs/V*PROGRESS.md`

## Verification Results

- **MCP Interface Parity**: `docs/reference/mcp-tools.md` generated from live `server.mcp` stdio schema (`33` tools, `3` static resources, `1` resource template, `4` prompts, `0` leftover/undocumented tools).
- **CLI & Env Parity**: `docs/reference/cli.md` and `docs/reference/configuration.md` verified against `cli.build_parser()` (`9` command groups) and `src/` `os.environ` / `os.getenv` lookups.
- **Links & Assets**: `39` Markdown files, `71` local links/assets checked -> `0` broken links; `4` self-contained SVG files rendered to PNG via `rsvg-convert` and visually inspected (fixed text clipping in `architecture.svg`).
- **External Links & Badges**: Verified HTTP `200` via `curl` for GitHub repository, `v1.0.0` release, `.whl`, `.tar.gz`, `SHA256SUMS.txt`, CI badge, Release badge, `docs.astral.sh/uv/`, and `github.com/microsoft/markitdown`.
- **Code/Deps Unchanged**: Zero changes to `src/`, `pyproject.toml`, `uv.lock`, version (`1.0.0`), or release tags (`v0.2.0`–`v1.0.0`).
