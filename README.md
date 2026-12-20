# career-scout-mcp

A production-quality MCP server that performs the entire job-hunting pipeline end-to-end: parse a resume → search all working job portals → rank by relevance to the resume → verify listings are live → return the freshest relevant jobs.

## Features

- **Resume Parsing**: Extracts structured profile from PDF, DOCX, MD, TXT via markitdown CLI (pipx-isolated, never imports the library)
- **Multi-Portal Search**: 9 core HTTP/RSS portals (Remotive, Arbeitnow, Jobicy, RemoteOK, Himalayas `/search`, Freshersworld, Hasjob, Hirist, WeWorkRemotely) + skill-routed Python.org RSS + configurable ATS boards (`ats_boards`: Greenhouse, Lever, Ashby, Workable, SmartRecruiters, Recruitee, Personio, Rippling, Breezy) + deterministic source routing (`source_router.py`) + incremental TTL/304 caching (`incremental.py`) + optional Adzuna + Exa web search + default-off optional/browser sources (`instahyre` 404 live, `naukri`, `foundit`, `bayt`, `linkedin`, `browser`)
- **Intelligent Eligibility & Ranking**: Explicit geographic/remote-region & seniority eligibility assessment (`eligible`, `incompatible`, `unknown`), unified boundary-aware skill matching (`C`, `R`, `Go`, `C++`, `C#`, `.NET`), experience-band compatibility, recency decay
- **Structured Verification**: Separates `listing_status` (`confirmed_live`, `confirmed_closed`, `spa_content_unavailable`, etc.) from `application_status` (`accessible`, `login_required`, `blocked`, etc.) with connection-time SSRF/redirect IP validation (`net_security.py`) and streaming byte caps
- **SQLite WAL + FTS5 Cache (v8)**: `~/.cache/career-scout/career_scout.db` (`0700`/`0600` permissions) with `first_seen_at`/`last_seen_at`/`closed_at`/`job_changes`, `source_sync_state`, `ats_registry`, `saved_searches`, `monitoring_runs`, `scheduler_leases`, `notification_outbox`, `market_snapshots`, `job_skill_features`, and transactional JSON import
- **Career & Market Intelligence**: Local-first skill demand, personalized skill-gap & what-if simulations, quartile salary analytics (separated by currency, period, and compensation type), conservative company hiring analytics, idempotent historical snapshots, and formula-safe CSV/Markdown exports (`career-scout-mcp intelligence ...`)
- **Proactive Monitoring & Notifications**: Explicit CLI worker (`career-scout-mcp monitor start|run-once|status`), saved searches, daily/weekly digests, DST-safe quiet hours, and optional `notify-send` desktop alerts (never starts automatically; cannot monitor while worker is stopped or host is offline)
- **MCP Tools**: 23 tools exposed via stdio transport with `AppContext` lifespan DI and complete `ToolAnnotations`

## Installation

```bash
git clone <repo-url>
cd career-scout-mcp
uv sync --frozen
# Or install with optional browser/Scrapling adapters:
# uv sync --frozen --extra browser
# python -m pip install "career_scout_mcp-0.4.0-py3-none-any.whl[browser]"
```

The base installation runs without browser libraries. For a local release wheel, run
`python -m pip install ./career_scout_mcp-0.4.0-py3-none-any.whl` and start
`career-scout-mcp`. Browser sources require the browser extra and explicit opt-in
via `include_optional` on `search_jobs` or `include_optional_sources` on
`find_jobs_for_resume`. `CAREER_SCOUT_DISABLE_BROWSER=1` disables browser execution.

Requires:
- Python 3.11+
- `markitdown` via pipx: `pipx install 'markitdown[all]'`
- Optional: `opencli` for browser-rendered pages, `mcporter` for Exa fallback

## Quick Start

```bash
# Start the MCP server (stdio transport)
uv run career-scout-mcp

# Manage saved searches & run monitoring explicitly (CLI)
uv run career-scout-mcp searches add --name india-py --query "python intern" --location "India" --interval 360
uv run career-scout-mcp monitor run-once
uv run career-scout-mcp notifications list
uv run career-scout-mcp digest --period daily

# Local Career & Market Intelligence (CLI, zero network calls)
uv run career-scout-mcp intelligence market --country India
uv run career-scout-mcp intelligence career --profile default --country India
uv run career-scout-mcp intelligence companies --country India
uv run career-scout-mcp intelligence snapshot --period daily
uv run career-scout-mcp intelligence trends --period daily

# Optional Linux user systemd service (manual install only):
# cp docs/systemd/career-scout-monitor.service ~/.config/systemd/user/
# systemctl --user enable --now career-scout-monitor.service

# Or use the tools directly from Python
from career_scout.server import find_jobs_for_resume
import asyncio

async def main():
    result = await find_jobs_for_resume(
        resume_path="/path/to/resume.pdf",
        query="java spring boot pune",
        max_age_days=14,
        min_score=40.0,
        limit=10,
    )
    print(f"Found {len(result.ranking.ranked)} relevant jobs")

asyncio.run(main())
```

## MCP Tools (33)

| Tool | Description |
|------|-------------|
| `find_jobs_for_resume` | One-shot pipeline: parse → search → rank → verify → re-score |
| `parse_resume_tool` | Extract structured profile from resume file (`profile_name`, `set_default` supported) |
| `search_jobs` | Search portals (or `local_only=True` SQLite FTS5 cache) with `only_new`, `limit`, `offset` |
| `rank_jobs_tool` | Score and rank job postings against a resume profile (includes structured `breakdown`) |
| `verify_jobs_tool` | Content-marker checks with independent listing and application verdicts |
| `get_job_details` | Load sanitized cached job details by canonical URL |
| `tailor_resume_for_job` | Compare a cached job against a resume profile for keyword gaps |
| `analyze_skill_gaps` | Read-only skill-gap frequency & per-currency/period salary insights over cached jobs |
| `source_health` | Check availability and status of job portals |
| `manage_ats_boards` | Explicit user-triggered ATS discovery on company career pages & reviewable `ats_registry` enable/disable |
| `track_application` | Save or update a tracked application (`follow_up_at`, `next_action`, `profile_name`, `applied_at`) |
| `get_follow_ups` | List `overdue`, `due_soon`, and `stale_active` application reminders |
| `get_application_status` | List tracked applications with summary stats |
| `analyze_application_outcomes` | Stage conversion funnel, response/interview latency, and per-source/profile rates |
| `export_applications` | Atomic, formula-safe (`0600`) CSV or Markdown export of tracked applications |
| `generate_application_bundle` | Atomic zip of tailored resume/cover-letter markdown + `job_tracker.csv` |
| `manage_saved_searches` | Create and manage persistent saved searches |
| `manage_notifications` | Inspect and manage local notifications and preferences |
| `run_monitoring_check` | Run a bounded monitoring cycle |
| `get_market_intelligence` | Analyze skill demand, salary and geographic distribution |
| `get_career_insights` | Compare a saved profile with locally observed skill demand |
| `get_company_intelligence` | Summarize observed hiring and lifecycle evidence |
| `manage_market_snapshots` | Create, read and export historical market snapshots |
| `search_semantic_jobs` | Search the local cache in lexical, semantic or hybrid mode |
| `find_similar_jobs` | Find open alternatives to a cached posting |
| `get_semantic_status` | Inspect local backend availability and index coverage |
| `build_semantic_index` | Build or refresh a bounded batch of local job vectors |
| `manage_resume_versions` | Import, list, inspect, select, compare, correct or remove local resume versions |
| `analyze_application_fit` | Map job requirements to resume evidence and explain readiness |
| `diagnose_and_plan_resume` | Deterministic resume diagnostics plus a traceable tailoring plan |
| `prepare_application_documents` | Evidence-based cover letter and optional safe application bundle |
| `prepare_interview_kit` | Practice topics, questions, STAR template and gap prompts |
| `summarize_application_outcomes` | Outcome analytics with explicit denominators and pending-state handling |

## MCP Resources & Prompts

- **Resources**:
  - `career://sources` — configured core, web-search, optional, and ATS board sources (no secrets/paths)
  - `career://applications` — summary counts and latest tracked applications from SQLite
  - `career://profiles` — saved profile names, skill counts, and default flag (no raw text/paths)
  - `career://jobs/{job_id}` — single cached job record by 64-hex key (sanitized, 4096-char cap)
- **Prompts**:
  - `discover_and_shortlist` — end-to-end discovery, verification, and tailoring workflow
  - `application_followup_check` — tracked application follow-up and outcome analysis workflow
  - `skill_gap_review` — cached market skill-gap and salary-insights review workflow
  - `application_writing_review` — evidence-grounding review of a resume or cover-letter draft

## Career Intelligence & Honest Reporting

- **Multi-Profile Management**: Pass `profile_name` and `set_default` to `parse_resume_tool`; inspect saved profiles via `career://profiles`.
- **Skill Taxonomy Boundaries**: `skills.py` normalizes common aliases (`k8s` → `kubernetes`, `psql` → `postgresql`, `dotnet` → `.net`) with strict word boundaries so short tokens (`java` vs `javascript`, `go` vs `google`, `c` vs `css`/`c++`) do not cross-match.
- **Salary Insights**: `salary.py` extracts only explicitly disclosed compensation (structured fields, INR LPA, or currency-prefixed values), groups strictly by `(currency, period)`, and flags `low_sample_size: true` (omitting `median`) when `n < 3`. Missing salaries are never estimated.
- **Lifecycle Funnel & Safe Export**: SQLite tracks `follow_up_at`, `next_action`, `profile_name`, and auto-stamped `applied_at`. `analyze_application_outcomes` computes unique-key stage funnels and median latency with `low_sample_size: true` when `n < 5` on `by_source`/`by_profile` (note: `salary.py` uses `n < 3` for compensation stats). `export_applications` writes atomically with `0600` permissions and neutralizes spreadsheet formula injection (OWASP CWE-1236) by prefixing `'` on cells starting with `=`, `+`, `-`, `@`, control whitespace, or full-width equivalents (note: Excel may strip the leading `'` if a user re-saves the CSV, and programmatic CSV readers should strip a leading `'` if raw strings are needed).

## Optional semantic search

Install `career-scout-mcp[semantic]`, run `career-scout-mcp semantic prepare`, and set `CAREER_SCOUT_SEMANTIC=1` before building the job index. The base installation and existing search behavior continue to work without model files or ML packages. See the [semantic guide](docs/semantic.md) for offline setup, migration, configuration, privacy and fallback behavior.

## Application intelligence

Import a resume, select a job, and get traceable preparation material:

```bash
career-scout-mcp resume import resume.md --activate
career-scout-mcp resume list
career-scout-mcp apply fit --job-file job.txt
career-scout-mcp apply diagnose --job-url https://jobs.example/1
career-scout-mcp apply tailor --job-file job.txt --output ./bundle
career-scout-mcp apply bundle --job-file job.txt --output ./bundle
career-scout-mcp apply interview --job-file job.txt
career-scout-mcp apply outcomes --days 90
```

- Every extracted claim keeps a source reference and an explicit status.
- Missing resume information is `unknown`, never `confirmed_missing`.
- Readiness is a coverage indicator, not a hiring probability or an ATS score.
- Cover letters, tailoring plans and interview kits are evidence-grounded; no
  external LLM is called and no application is submitted.
- PDF/DOCX import is optional and reuses the existing markitdown bridge.

See the [application intelligence guide](docs/application-intelligence.md) and
the [resume import and privacy page](docs/resume-import-privacy.md). Evaluation
results are in
[application evaluation](docs/benchmarks/v0.8.0-application-evaluation.md) and
[benchmarks](docs/benchmarks/v0.8.0-benchmark.md).

## Configuration (Environment Variables)

- `XDG_CACHE_HOME`: Overrides base cache directory (defaults to `~/.cache`).
- `CAREER_SCOUT_DB_PATH`: Overrides SQLite database path (defaults to `<cache_root>/career_scout.db`).
- `CAREER_SCOUT_BUNDLE_DIR`: Restricts `generate_application_bundle` output directory (defaults to `<cache_root>/bundles`).
- `CAREER_SCOUT_EXPORT_DIR`: Restricts `export_applications` output directory (falls back to `CAREER_SCOUT_BUNDLE_DIR`, then `<cache_root>/exports`).
- `CAREER_SCOUT_ATS_BOARDS_PATH` points to a JSON file for any supported ATS provider and defaults to `<cache_root>/ats_boards.json`.
  ```json
  {
    "boards": [
      {"provider": "greenhouse", "token": "acme", "company": "Acme Corp"},
      {"provider": "lever", "token": "example", "company": "Example"},
      {"provider": "ashby", "token": "startup", "company": "Startup"}
    ]
  }
  ```
- `CAREER_SCOUT_MCPORTER_PATH`: Explicit path to `mcporter` binary for Exa fallback.
- `CAREER_SCOUT_OPENCLI_PATH`: Explicit path to `opencli` binary for browser adapter.
- `CAREER_SCOUT_DISABLE_BROWSER=1`: Disables all Scrapling/Chromium browser worker spawns.
- `CAREER_SCOUT_TEST_RESUME`: Resume path for opt-in `CAREER_SCOUT_E2E=1` live e2e tests.
- `CAREER_SCOUT_ADZUNA_APP_ID` / `CAREER_SCOUT_ADZUNA_APP_KEY`: Optional credentials enabling the `adzuna` adapter (disabled when unset).

> **Public Publishing Note**: Git history prior to commit `1760d0f` contains historical local username/path references; review or squash/filter history before publishing to a public remote.

## Architecture

```
src/career_scout/
├── models.py          # Pydantic v2 domain models (frozen, validated)
├── resume.py          # markitdown CLI bridge + profile extraction
├── skills.py          # Normalized skill taxonomy & strict boundary matching
├── salary.py          # Explicit salary extraction & per-currency aggregation
├── rank.py            # Pure scoring functions + explainable breakdown
├── verify.py          # SSRF-safe content-marker liveness verifier
├── dedup.py           # Cross-portal job deduplication
├── sqlite_store.py    # SQLite WAL + FTS5 store with legacy JSON import
├── store.py           # Cache & application-tracking facade
├── adapters/
│   ├── ats_boards.py  # Configurable Greenhouse, Lever, Ashby JSON boards
│   ├── base.py        # Protocol + shared httpx client + retry policy
│   ├── remotive.py    # Remotive JSON API
│   ├── arbeitnow.py   # Arbeitnow JSON API
│   ├── jobicy.py      # Jobicy JSON API
│   ├── remoteok.py    # RemoteOK JSON API (legal notice skip)
│   ├── himalayas.py   # Himalayas cursor paging (20/page cap)
│   ├── freshersworld.py # Freshersworld HTML cards + .jobs-list sentinel
│   ├── hirist.py      # Hirist companion JSON feed
│   ├── weworkremotely.py # WeWorkRemotely RSS feeds
│   ├── instahyre.py   # Instahyre API (default-off optional; 404 live)
│   ├── exa.py         # Exa MCP / mcporter fallback (web search)
│   ├── browser.py     # OpenCLI/Chromium renderer (opt-in, degradable)
│   ├── scrapling.py   # Opt-in Scrapling portal adapters
│   ├── scrapling_pool.py   # Subprocess-isolated Scrapling worker pool
│   └── scrapling_worker.py # Isolated StealthySession subprocess worker
└── server.py          # MCPServer with 16 tools & AppContext lifespan DI
```

## Key Design Decisions

- **Never return empty list for failure** — every portal reports `SourceHealth` with exact reason (`ok`, `empty`, `needs_login`, `blocked`, `unavailable`, `error`)
- **Verification uses content markers** — an earlier verifier reported 8 dead pages as LIVE because it tested `len(body) > 300` and accepted a 403 JSON error body
- **Recency is first-class** — `posted_at` is ISO-8601 or `None`; undated listings never rank as "latest"
- **Experience band parsed from page body** — titles are unreliable (Josh Software: junior-looking title, body said "4-5 years")
- **Browser adapter degrades gracefully** — everything works without Chromium; browser adapter reports why unavailable, never crashes
- **Cache safe for spawned child processes** — resolves `~/.cache/career-scout` via `XDG_CACHE_HOME` + `Path.home()`, never CWD

## Browser lifecycle

Optional Scrapling search adapters (`foundit`, `bayt`, `naukri`, `linkedin`) and
`browser` are strictly opt-in (`include_optional_sources=True`) and never spawn on
default server startup or core searches. When enabled, `ScraplingSessionPool` runs
each `StealthySession` inside a dedicated child subprocess (`scrapling_worker.py`)
in its own POSIX process group (`start_new_session=True`), so timeouts, cancellations,
and lifespan shutdown send `SIGTERM` → `SIGKILL` to the entire process group and
exit cleanly without hanging the MCP server.

Scrapling health probes check a portal's homepage through the pool. A successful
probe shows reachability, not that the portal's job search or selectors work.

## Security & Audit Caveats

- **SSRF & Redirects**: `net_security.py` provides `SSRFSafeHTTPTransport` + `SSRFSafeNetworkBackend` (built on `httpx.AsyncBaseTransport` and `httpcore.AsyncNetworkBackend`), resolving DNS once at `connect_tcp` time, failing closed on any non-public IP (loopback, RFC1918, link-local/`169.254.169.254`, multicast, reserved, unspecified, IPv4-mapped IPv6), and connecting directly to the validated IP while preserving TLS SNI, certificate hostname verification, and HTTP `Host` headers. `verify.py`, `ats_boards.py`, `ats_discovery.py`, and `create_http_client()` set `trust_env=False` and revalidate every redirect hop. **Browser caveat**: Optional Chromium/OpenCLI subprocesses (`CAREER_SCOUT_DISABLE_BROWSER=1` default) use Chromium's own network stack rather than `SSRFSafeHTTPTransport`; keep untrusted browser navigation disabled or run inside an external OS/container egress boundary.
- **Tiered Shortlist & Source Coverage**: `JobRankingResult` separates `recommended` (Tier A: confirmed-eligible), `review_required` (Tier B: unknown eligibility/incomplete evidence), and `excluded` (Tier C: incompatible/below threshold). Tier A eligibility does not imply listing liveness until verified. Public India portal feeds (`hirist`, `freshersworld`) currently yield sparse internship inventory; configure company ATS boards for stronger India internship coverage.
- **ATS `apply_url` Contract**: Greenhouse's public job-board API exposes only `absolute_url` (no separate apply endpoint), so `ats_boards.py` sets `apply_url=None` for Greenhouse postings rather than duplicating `url`.
- **FTS5 Punctuation Scan Ceiling**: Queries containing punctuation skills (`C++`, `C#`, `.NET`) apply a strict boundary regex post-filter over at most `max_scan=500` FTS5 candidate rows to bound latency on large caches.
- **Bundle & Export Bounds**: `generate_application_bundle` caps inputs at 50 URLs and 10 MiB CSV, sanitizes CSV cells, and writes atomically (`0600` permissions) inside `CAREER_SCOUT_BUNDLE_DIR`; `track_application` bounds `title`/`company` (300 chars), `source` (100 chars), `next_action` (500 chars), and `notes` (2000 chars).

## Testing

```bash
# Offline parser unit tests (saved fixtures)
uv run pytest tests/test_adapters_offline.py tests/test_resume_offline.py -v

# Offline rank + verify semantics
uv run pytest tests/test_rank.py tests/test_verify.py -v

# End-to-end on real resume
uv run pytest tests/test_e2e_resume.py -v
```

## Harness Registration

The MCP is registered in all four harnesses:
- **OpenCode**: `~/.config/opencode/opencode.json`
- **Claude Code**: `~/.claude.json`
- **Codex**: `~/.codex/config.toml`
- **Hermes**: `~/.hermes/mcp.json`

Companion skill at `~/.agents/skills/career-scout/SKILL.md` symlinked into all 8 harness skill dirs.

## License

MIT

## Database Backup & Restore

Use the SQLite-consistent backup/restore commands (safe during active WAL writes; `restore` refuses to overwrite existing files):

```bash
career-scout-mcp db backup /path/to/career_scout.bak.db
career-scout-mcp db restore /path/to/career_scout.bak.db /path/to/restored.db
```

Note: SQLite WAL files and backups cannot guarantee cryptographic erasure of deleted rows from underlying storage devices.

## Platform & Python Support Matrix

| Target | Status | Notes |
|---|---|---|
| Linux x86_64 (`Python 3.11`) | **Verified** | Full offline test suite, CLI, MCP stdio, SQLite WAL+FTS5, and 60-minute soak tested. |
| Linux (`Python 3.12+`) | **Expected / Unverified** | `requires-python = ">=3.11"`, not tested in local CI. |
| macOS / Windows | **Unverified** | Not tested on macOS or Windows; POSIX `start_new_session` / `notify-send` / `systemd` helpers are Linux-oriented. |

## Stable vs Experimental Features

- **Stable**: Multi-source HTTP/ATS discovery, deterministic boundary-aware ranking & eligibility filtering, SQLite v10 persistence (`WAL` + `FTS5`), application tracking/exports/bundles, persistent monitoring & notifications, market/career/company intelligence, and deterministic application readiness/evidence workflows.
- **Experimental (Opt-in)**: Local CPU ONNX semantic retrieval (`[semantic]` extra + `CAREER_SCOUT_SEMANTIC=1`), optional browser adapters (`[browser]` extra + `include_optional_sources=True`), and PDF/DOCX conversion via external `markitdown`.

## Search, eligibility, and verification in v0.3.0

Use role synonyms and canonical skills in free text. `Software Engineering Intern +Python -sales` requires Python and excludes sales. Use quotation marks for a required phrase, such as `"payment processing"`. Local search gathers up to 500 FTS5 candidates and applies contextual matching before pagination. Deep pages can run out within that budget. Live relevance filtering depends on the tool and source.

Eligibility is an evidence-based estimate. `unknown` means location, work authorization, or other required evidence needs confirmation. Inspect `eligibility_reasons` before proceeding. The pipeline reports how many shortlist slots it filled and can return zero.

Listing statuses are `confirmed_live`, `confirmed_closed`, `blocked`, `unreachable`, `insufficient_evidence`, and `spa_content_unavailable`. Application statuses are `accessible`, `login_required`, `blocked`, `unreachable`, `closed`, `unknown`, and `not_provided`. Use both statuses when interpreting legacy `is_live`. A blocked application can occur on a confirmed-live listing. The recognized WeWorkRemotely account-registration response is treated as login-required.

On first open, SQLite upgrades v3 to v4 transactionally. Job observations advance on writes from discovery. Cache reads and local searches leave observation counts intact. Confirmed closure sets `closed_at`; temporary failures retain it. Confirmed reopening clears it and records a change event. The registry preserves each provider/token pair and discovery starts disabled.

## ATS configuration

For example, save this file and set `CAREER_SCOUT_ATS_BOARDS_PATH` to its path.

```json
{
  "boards": [
    {"provider": "greenhouse", "token": "stripe", "company": "Stripe"},
    {"provider": "workable", "token": "huggingface", "company": "Hugging Face"},
    {"provider": "smartrecruiters", "token": "SmartRecruiters"},
    {"provider": "recruitee", "token": "bunq"},
    {"provider": "personio", "token": "personio"}
  ]
}
```

Call `manage_ats_boards` with `action="discover"` and a public company career URL. Review the returned boards or use `action="list"`, then call `action="enable"` with the provider and board token. Supported providers also include Lever and Ashby. Employer boards need a public feed. Personio requires an enabled XML feed and currently uses the `.com` endpoint. Workable uses a hosted public widget endpoint. Recruitee uses the hosted public offers endpoint, which is distinct from its authenticated employer API. Set both `CAREER_SCOUT_ADZUNA_APP_ID` and `CAREER_SCOUT_ADZUNA_APP_KEY` to opt into Adzuna.

On the 2,412-job development corpus, the four-profile evaluation achieved **29/33 (87.9%)** returned Top-10 precision and **29/40 (72.5%)** fixed-slot Precision@10 (full-time profiles: **26/30 = 86.7%**; internship profile: **3/3** returned / **3/10** completeness due to India internship source inventory limits — the 80% aggregate fixed-slot target is not met). On the 12-posting synthetic holdout (`benchmarks/release-v030-holdout.json`), internship retrieval matched **6/6** relevant postings, rejected **4/4** irrelevant postings, and achieved **6/8 (75.0%)** strict precision. See the [release-hardening report](docs/RELEASE-HARDENING-v0.3.0.md) for labels, denominators, and live verification results.

### Deployment boundary

All Python/HTTPX network paths (`verify.py`, `ats_boards.py`, `ats_discovery.py`, and `adapters/*`) use `SSRFSafeHTTPTransport` + `SSRFSafeNetworkBackend` (`net_security.py`), which resolves DNS once at `connect_tcp` time, fails closed on any non-public IP (loopback, RFC1918, link-local/`169.254.169.254`, multicast, reserved, unspecified, IPv4-mapped IPv6), and connects directly to the validated IP while preserving TLS SNI, certificate hostname verification, HTTP `Host` headers, and `trust_env=False`. Optional Chromium/OpenCLI browser subprocesses (`CAREER_SCOUT_DISABLE_BROWSER=1` by default) use Chromium's own network stack rather than `SSRFSafeHTTPTransport`; keep browser sources disabled unless running inside an external OS/container egress boundary.
