# Troubleshooting & Platform Support

## Platform & Python Support Matrix

| Target | Status | Notes |
|---|---|---|
| Linux `x86_64`, Python `3.11.16` | **Verified** | Full offline suite (`450 passed`), `[semantic]` actual-model suite (`19 passed`), 60m soak, CLI, and MCP stdio verified. |
| Linux, Python `3.12+` | **Declared / Unverified** | `requires-python = ">=3.11"` in `pyproject.toml`; not tested in local CI. |
| macOS / Windows | **Unverified** | Not tested on macOS or Windows; POSIX `start_new_session`, `notify-send`, and `systemd` helpers target Linux. |

## Common Issues

1. **MCP executable not found (`ENOENT`)**: Run `which career-scout-mcp` and put the absolute path in your MCP client's `"command"` field.
2. **Installation failure / Python version error**: Ensure `python3 --version` is `>= 3.11` and install inside a venv or `uv tool`.
3. **Empty search results**: Check `source_health()`; verify `local_only` is `False` for live queries or widen location/experience filters (`review_required` holds unknown-eligibility jobs).
4. **Source timeouts & rate limits (HTTP 429/403)**: Transient failures are reported in `source_health` and do not close existing cached jobs; retry later or query `local_only=True`.
5. **Stale cached jobs**: Run `verify_jobs_tool` on shortlisted URLs or re-run live `search_jobs`.
6. **Database lock errors (`database is locked`)**: Ensure no stale process holds an exclusive lock; `SqliteStore` and `semantic_index` configure `WAL` and `busy_timeout=5000`.
7. **Backup or restore fails**: `db restore` refuses to overwrite existing files or symlinks—target a fresh path. Newer schema versions (`user_version > 10`) are rejected to prevent silent downgrades.
8. **Monitoring worker not running**: The MCP server never starts background polling; run `career-scout-mcp monitor run-once` or `career-scout-mcp monitor start`.
9. **Missing semantic dependencies**: Install the `[semantic]` extra and set `CAREER_SCOUT_SEMANTIC=1`.
10. **Missing prepared model artifacts**: Run `career-scout-mcp semantic prepare-model` explicitly while online.
11. **PDF/DOCX converter unavailable (`MARKITDOWN_NOT_FOUND`)**: Install `pipx install 'markitdown[all]'` or set `CAREER_SCOUT_MARKITDOWN_PATH`, or use `.md`/`.txt` resumes.
12. **Restricted `[browser]` functionality**: Optional `[browser]` adapters fail closed when `orjson <= 3.13.0` (`PYSEC-2026-4403..4406`) is installed; use HTTP/ATS discovery instead.
13. **Export path rejected**: MCP `export_applications` / `generate_application_bundle` / `prepare_application_documents` restrict `output_dir` to `CAREER_SCOUT_EXPORT_DIR` / `CAREER_SCOUT_BUNDLE_DIR` / `cache_root` and refuse symlinks.
