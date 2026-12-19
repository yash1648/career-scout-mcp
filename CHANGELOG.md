# Changelog

All notable changes to `career-scout-mcp` are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [0.2.0] - 2026-12-19

### Added
- **Configurable ATS Boards**: Public unauthenticated JSON feed adapter (`ats_boards.py`) supporting Greenhouse, Lever, and Ashby via `CAREER_SCOUT_ATS_BOARDS_PATH`.
- **Cross-Portal Deduplication & Incremental Discovery**: Deterministic URL and normalized `(company, title, location)` deduplication (`dedup.py`), `only_new` / `local_only` / `limit` / `offset` parameters on `search_jobs`, and FTS5 local cache querying.
- **SQLite WAL + FTS5 Store**: Stdlib `sqlite3` persistence (`sqlite_store.py`, `PRAGMA user_version = 3`) with `0700`/`0600` permissions, `application_events` transition history, and zero-data-loss one-time import of legacy JSON caches.
- **Career Intelligence**: Normalized skill taxonomy with strict word boundaries (`skills.py`), multi-profile management (`profile_name`, `set_default`), explicit salary extraction & per-currency/period stats (`salary.py`), explainable ranking `breakdown`, and `analyze_skill_gaps` MCP tool.
- **Application Lifecycle & Safe Export**: Follow-up scheduling (`follow_up_at`, `next_action`, `profile_name`, auto-stamped `applied_at`), `get_follow_ups` reminders (`overdue`, `due_soon`, `stale_active`), `analyze_application_outcomes` stage funnel & response latency, and `export_applications` (atomic `0600` CSV with OWASP CWE-1236 formula neutralization or escaped Markdown).
- **MCP 2.3.0 Ergonomics**: `AppContext` lifespan DI (no mutable module globals), complete 4-hint `ToolAnnotations` across all 15 tools, read-only resources (`career://sources`, `career://applications`, `career://profiles`, `career://jobs/{job_id}`), and workflow prompts (`discover_and_shortlist`, `application_followup_check`, `skill_gap_review`).
- **CI Baseline**: Offline GitHub Actions workflow (`.github/workflows/ci.yml`) running `ruff check src tests` and `pytest -m "not e2e"`.

### Changed
- **Subprocess Browser Isolation**: Replaced `ThreadPoolExecutor` in `scrapling_pool.py` with isolated `scrapling_worker.py` subprocesses (`start_new_session=True`, process-group `SIGTERM` -> `SIGKILL` cleanup) and kept browser adapters (`foundit`, `bayt`, `naukri`, `linkedin`, `browser`) opt-in.
- **Post-Verification Re-Scoring**: `find_jobs_for_resume` merges enriched live details without overwriting richer search-time fields and re-scores confirmed-live jobs.
- **Adapter Reliability & Portability**: Fixed Exa MCP `notifications/initialized` handshake and empty-result handling, added Freshersworld `.jobs-list` sentinel and fallback detection, fixed WeWorkRemotely `health()` reporting, demoted `instahyre` to default-off (404 live), and replaced hardcoded local paths with `CAREER_SCOUT_*` env vars and `shutil.which`.
- **Code Quality**: Resolved all `ruff check src tests` lint findings across `src/` and `tests/`.

### Security
- **SSRF & HTTP Hardening**: Hop-by-hop redirect validation (max 5 hops), non-canonical IPv4 literal rejection via `socket.inet_aton`, private/loopback/link-local/IPv4-mapped IPv6 blocking, streaming byte caps, and `trust_env=False` on untrusted `httpx.AsyncClient` fetches (`verify.py`, `adapters/base.py`, `adapters/himalayas.py`).
- **Bundle & Input Hygiene**: `CAREER_SCOUT_BUNDLE_DIR` / `CAREER_SCOUT_EXPORT_DIR` path/symlink boundaries, atomic same-directory temp writes (`0600`), 50-URL / 10 MiB bundle CSV caps, CSV formula neutralization, and bounded `sanitize_external_text` on stored/returned fields.
- **FTS5 Scan Ceiling**: Bounded punctuation-skill (`C++`, `C#`, `.NET`) post-filtering in `search_jobs_fts` with `max_scan=500`.

## [0.1.0] - Initial Baseline (`b0a56e3`)

- Initial local MCP server for resume parsing (`markitdown`), multi-portal job search, deterministic ranking, content-marker verification, and JSON application tracking.
