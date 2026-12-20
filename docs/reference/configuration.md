# Configuration & Environment Reference

All configuration is via standard environment variables; no `.env` loader or external secret manager is required.

| Variable | Purpose | Default | Required | Security / Notes |
|---|---|---|---|---|
| `XDG_CACHE_HOME` | Base cache directory (`$XDG_CACHE_HOME/career-scout/`) | `~/.cache` | No | Cache dirs created `0o700`. |
| `CAREER_SCOUT_DB_PATH` | Override SQLite database file path | `<cache_root>/career_scout.db` | No | Created `0o600`; rejects symlinks. |
| `CAREER_SCOUT_ATS_BOARDS_PATH` | Path to user-configured ATS boards JSON | `<cache_root>/ats_boards.json` | No | Must be valid JSON; slugs strictly validated. |
| `CAREER_SCOUT_BUNDLE_DIR` | Allowed root for `generate_application_bundle` & `prepare_application_documents` | `<cache_root>` | No | Symlinks and outside-root paths rejected. |
| `CAREER_SCOUT_EXPORT_DIR` | Allowed root for `export_applications` | `CAREER_SCOUT_BUNDLE_DIR` or `<cache_root>` | No | Symlinks and outside-root paths rejected. |
| `CAREER_SCOUT_MARKITDOWN_PATH` | Explicit path to `markitdown` executable for PDF/DOCX resumes | `~/.local/bin/markitdown` / `PATH` | No | Executed with `shell=False` and timeout. |
| `CAREER_SCOUT_DISABLE_BROWSER` | Set `"1"` to disable all optional browser adapters | Unset (`0`) | No | Recommended in offline/CI environments. |
| `CAREER_SCOUT_SEMANTIC` | Set `"1"` to enable optional `[semantic]` ONNX backend | Unset (`0`) | No | Opt-in only; requires prepared model. |
| `CAREER_SCOUT_SEMANTIC_BATCH` | ONNX embedding batch size (`1..64`) | `"16"` | No | Bounds inference memory. |
| `CAREER_SCOUT_SEMANTIC_TOKENS` | Max tokenizer sequence length | `"128"` | No | Bounds CPU inference latency. |
| `CAREER_SCOUT_SEMANTIC_THREADS` | ONNX Runtime CPU thread count | `"2"` | No | Bounds CPU usage. |
| `CAREER_SCOUT_ADZUNA_APP_ID` | Optional Adzuna API app ID | Unset | No | Optional; Adzuna stays disabled if unset. |
| `CAREER_SCOUT_ADZUNA_APP_KEY` | Optional Adzuna API key | Unset | No | Never logged or persisted to SQLite. |
| `CAREER_SCOUT_MCPORTER_PATH` | Optional `mcporter` binary path for Exa adapter | `PATH` lookup | No | Exa remains optional. |
| `CAREER_SCOUT_OPENCLI_PATH` | Optional `opencli` binary path for browser adapter | `PATH` lookup | No | Disabled by default. |
