# Changelog

All notable changes to `career-scout-mcp` are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [1.0.0] - 2026-12-20

### Security & Hardening
- **Shared Output Directory Containment (`server.py`)**: Extracted `_resolve_safe_output_dir` and enforced `CAREER_SCOUT_BUNDLE_DIR`/`CAREER_SCOUT_EXPORT_DIR`/`cache_root` containment and symlink rejection on `prepare_application_documents` and `get_market_intelligence(export)`, matching `export_applications` and `generate_application_bundle`.
- **XML XXE/DOCTYPE Hardening (`adapters/weworkremotely.py`)**: Migrated RSS parsing from stdlib `ElementTree` to `lxml.etree.XMLParser(resolve_entities=False, no_network=True, dtd_validation=False, load_dtd=False)` with explicit `<!DOCTYPE`/`<!ENTITY` rejection.
- **AppContext Root Forwarding (`server.py`)**: Forwarded `app_ctx.cache_root` to all `appintel` MCP tools (`manage_resume_versions`, `analyze_application_fit`, `diagnose_and_plan_resume`, `prepare_application_documents`, `prepare_interview_kit`).
- **Optional Browser Fail-Closed Guard (`adapters/scrapling.py`, `uv.lock`)**: Upgraded `certifi` (`2026.11.20`), `soupsieve` (`4.1.6`), and `opentelemetry-api` (`1.46.2`) in `uv.lock`; added a fail-closed guard disabling optional `[browser]` execution when transitive `orjson` `3.8.4..3.13.0` (`PYSEC-2026-4403..4406`, no upstream fix available) is installed.
- **Portability (`resume.py`)**: Added `CAREER_SCOUT_MARKITDOWN_PATH` and `shutil.which("markitdown")` fallback in `_markitdown_command`.

### Database Reliability
- **Schema Guard & Concurrency (`sqlite_store.py`, `semantic_index.py`)**: Rejected unsupported newer schemas (`user_version > SQLITE_SCHEMA_VERSION`) instead of silently opening them, and added `timeout=5.0` + `PRAGMA busy_timeout=5000` to direct read-only/index connections.
- **Backup & Restore (`sqlite_store.py`, `cli.py`)**: Added `SqliteStore.backup_database`, `restore_database` (using `sqlite3.Connection.backup()`, `PRAGMA integrity_check`, `0o600` atomic writes, symlink rejection, and non-overwrite protection), and `career-scout-mcp db backup|restore`.

### Performance
- **10K Market Analytics Optimization (`models.py`, `market_intelligence.py`, `server.py`, `cli.py`)**: Added bounded `@lru_cache(maxsize=16384)` on `canonicalize_url`, `validate_jobs=False` for persisted SQLite analytics reads, and `_fast_job_from_payload`, reducing 10K `skill_demand` to `448.2 ms` (target `<500 ms`), `career_insights` to `492.2 ms` (target `<500 ms`), and `company_hiring` to `310.0 ms`, with 50K ingestion at `11.18 s` and `168.0 MiB` peak RSS.

### Audits & Verification
- Added `docs/audits/v1.0.0-architecture-audit.md`, `docs/audits/v1.0.0-security-audit.md`, `docs/benchmarks/v1.0.0-benchmark.md`, and stabilization tests (`test_v100_stabilization.py`, `test_v100_database_integrity.py`, `test_v100_source_reliability.py`, `test_v100_scheduler_soak.py`).

## [0.8.0] - 2026-12-20

### Added
- **Resume ingestion and evidence (`appintel/`)**: bounded local ingestion of plain text, Markdown and structured JSON, with optional PDF/DOCX through the existing markitdown bridge. Every extracted skill, role, education entry, certification, project, achievement and metric keeps a source reference and an explicit status (explicit, user-confirmed, inferred, ambiguous, unknown). Contact details are flagged but redacted before storage.
- **Resume version management**: import, list, inspect, select, compare, confirm/correct evidence and remove versions, with content-digest duplicate detection and no silent overwrite.
- **SQLite v10**: three additive tables (`resume_documents`, `resume_evidence`, `application_preparations`) plus an audit table (`resume_events`). Existing candidate and application data is untouched; migration and rollback are transactional.
- **Requirement analysis and evidence matching**: mandatory/preferred separation, alternative groups ("Python or Java"), explicit experience minimums, education, location, employment type, seniority and work authorization. Statuses are `matched`, `partially_matched`, `confirmed_missing`, `unknown` and `explicitly_incompatible`; a missing resume mention is never confirmed absence.
- **Application readiness**: explainable components with numerator, denominator, assumptions and missing-data handling. It is explicitly not a hiring probability or ATS score.
- **Resume diagnostics**: deterministic document observations separated from general recommendations, with no vendor-specific ATS claims.
- **Tailoring plans, cover letters, interview kits and bundles**: every proposed statement cites evidence; placeholders replace unknown motivation; bundles are exported as Markdown/JSON/CSV/ZIP with atomic private writes, traversal and symlink protection and CSV formula escaping.
- **Application outcome intelligence**: explicit denominators for response, interview and offer conversion, time to first response, stage durations, resume-version comparisons, small-sample warnings and no causal claims. Pending applications are never treated as rejections.
- **Optional semantic matching**: reuses the existing local BGE backend only when explicitly enabled. Hints never establish a qualification and never override hard eligibility.
- **MCP and CLI**: six additive MCP tools (`manage_resume_versions`, `analyze_application_fit`, `diagnose_and_plan_resume`, `prepare_application_documents`, `prepare_interview_kit`, `summarize_application_outcomes`; 33 total, all 27 v0.7.0 tools preserved) and `resume`/`apply` CLI command groups.
- **Evaluation and benchmarks**: 22 synthetic candidate-job cases, outcome arithmetic ground truth, and latency/memory reports in `docs/benchmarks/v0.8.0-application-evaluation.md` and `docs/benchmarks/v0.8.0-benchmark.md`.

### Security
- File size, page count, archive entry count, decompressed size, compression ratio, text length and line count are bounded. Macros, embedded objects, links and external references are never executed. Job descriptions and resumes are treated as untrusted data, not instructions.
- No new mandatory dependency, paid API, external LLM service or network inference was added.

## [0.7.0] - Unreleased

- Added optional CPU ONNX semantic retrieval, an explicit model preparation command, and a resumable SQLite v9 job embedding index.
- Added local lexical, semantic and hybrid search, similar-job discovery, profile evidence and per-result ranking explanations. Existing MCP schemas and search defaults are preserved.
- Indexed closed-job repost checks, reduced feature extraction work, and streamed analytical reads.
- Added frozen retrieval judgments, performance benchmarks and tests for migrations, offline inference, failure handling and eligibility.

## [0.6.0] - 2026-12-20

### Added
- **Skill Demand & Personalized Career Intelligence (`market_intelligence.py`)**: Canonical skill frequency (at most once per unique job), required vs preferred splits, co-occurrence pairs, common stacks, candidate skill coverage, explainable learning priorities, transferable/complementary skills, readiness indicators, and what-if skill-match simulations.
- **Salary & Company Hiring Intelligence (`salary.py`, `market_intelligence.py`)**: Quartiles (`q1`, `q3`, `iqr`), compensation type separation (`internship_stipend`, `contract_rate`, `full_time_base`), disclosure rates, explicit annualization assumptions, conservative company identity normalization, openings/closures/reposts, and geographic/India/role breakdowns.
- **SQLite v8 & Historical Snapshots (`sqlite_store.py`)**: Transactional migrations through SQLite v8 adding `market_snapshots` (idempotent daily/weekly snapshots with source-coverage Jaccard overlap qualification) and `job_skill_features` (versioned, content-digest-keyed skill feature cache with bounded resumable backfill).
- **MCP, CLI & Safe Reports (`server.py`, `cli.py`)**: Added 4 coherent MCP tools (`get_market_intelligence`, `get_career_insights`, `get_company_intelligence`, `manage_market_snapshots`; 23 total tools preserving all 19 v0.5.0 schemas), `intelligence` CLI subcommands, and formula-safe CSV/Markdown report exports.

## [0.5.0] - 2026-12-20

### Added
- **SQLite v6 & Persistent Saved Searches (`sqlite_store.py`)**: Transactional v5-to-v6 migration adding `saved_searches`, `monitoring_runs`, `scheduler_leases`, `search_observations`, `notification_outbox`, `notification_attempts`, and `notification_preferences`.
- **Persistent Monitoring Worker (`monitor.py`)**: Asynchronous due-search scheduler with expiring leases, bounded concurrency, exponential backoff + jitter, graceful cancellation, first-run baseline suppression, and deterministic change detection (new eligible, review-required, newly eligible, material content changes, confirmed closures).
- **Notification Engine (`notifications.py`)**: Idempotent local outbox (`dedup_key`), daily/weekly digests, application follow-up reminders, DST-safe quiet hours (`zoneinfo`), and optional Linux `notify-send` alerts (safe argv, no shell, zero PII).
- **MCP & CLI Integration (`server.py`, `cli.py`, `__main__.py`, `docs/systemd/career-scout-monitor.service`)**: Added 3 coherent MCP tools (`manage_saved_searches`, `manage_notifications`, `run_monitoring_check`; 19 total tools preserving all 16 v0.4.0 schemas), standalone CLI subcommands (`monitor`, `searches`, `notifications`, `digest`), and an optional user-level systemd service example.

## [0.4.0] - 2026-12-20

### Added
- **Source Expansion**: Added `hasjob` (Indian tech startups & internships JSON feed), `python_org_rss` (Python.org Jobs RSS with DTD/XXE-disabled XML parsing), and **Rippling** & **Breezy HR** ATS providers (9 total ATS providers).
- **SQLite v5 & Curated ATS Registry**: Transactional v4-to-v5 migration adding `source_sync_state`, `categories_json`, `india_jobs_count`, `intern_jobs_count`, `etag`/`last_modified`/`content_hash`, backoff, and automatic suspension separate from manual disablement, plus provenance-validated `curated_ats_registry.json` and `scripts/validate_ats_registry.py`.
- **Intelligent Source Routing (`source_router.py`)**: Deterministic location-, seniority-, internship-, and skill-aware source prioritization with explainable `routing` metadata on `JobSearchResult`.
- **Incremental Discovery (`incremental.py`)**: Query-aware cache keys, conditional HTTP (`If-None-Match`/`If-Modified-Since`/304), TTL freshness, per-host rate limits, global request/wall budgets, and fair ATS board rotation.
- **Direct Career-Page Discovery (`ats_discovery.py`)**: Added Rippling/Breezy URL detection, full schema.org `JobPosting` JSON-LD extraction, and bounded `robots.txt` / `sitemap.xml` discovery with safe XML parsing.

## [0.3.0] - 2026-12-20

- Added connection-time DNS validation and validated-IP connection pinning (`net_security.py`: `SSRFSafeHTTPTransport` + `SSRFSafeNetworkBackend`) across `verify.py`, `ats_boards.py`, `ats_discovery.py`, and `create_http_client()`, preserving TLS SNI, hostname verification, HTTP `Host`, `trust_env=False`, and hop-by-hop redirect checks (optional browser subprocesses remain outside this transport and require external egress isolation if enabled).
- Added boundary-aware role and skill search, internship title/employment-type variants, explicit required/excluded terms, primary-stack conflict checks, and bounded local FTS5 candidate scanning.
- Added tiered shortlist outputs (`recommended` Tier A, `review_required` Tier B, `excluded` Tier C), explicit eligibility uncertainty, and separated `listing_status` from `application_status` in `verify.py`.
- Added Workable, SmartRecruiters, Recruitee, and Personio XML (XXE/DTD/network-disabled) ATS feeds, optional key-gated Adzuna, and reviewable `manage_ats_boards` discovery.
- Added transactional SQLite v4 migration (`ats_registry`, `first_seen_at`/`last_seen_at`/`closed_at`, `job_changes`, and `possible_repost` tracking).
- Kept browser dependencies optional under `[browser]` and documented India internship source coverage limitations.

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
