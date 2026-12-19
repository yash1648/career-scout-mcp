# career-scout-mcp

A production-quality MCP server that performs the entire job-hunting pipeline end-to-end: parse a resume → search all working job portals → rank by relevance to the resume → verify listings are live → return the freshest relevant jobs.

## Features

- **Resume Parsing**: Extracts structured profile from PDF, DOCX, MD, TXT via markitdown CLI (pipx-isolated, never imports the library)
- **Multi-Portal Search**: 8 core HTTP/RSS portals (Remotive, Arbeitnow, Jobicy, RemoteOK, Himalayas, Freshersworld, Hirist, WeWorkRemotely) + configurable ATS boards (`ats_boards`: Greenhouse/Lever/Ashby) + Exa web search + default-off optional/browser sources (`instahyre` 404 live, `naukri`, `foundit`, `bayt`, `linkedin`, `browser`)
- **Intelligent Ranking**: Skill overlap (must-have vs nice-to-have), experience-band compatibility (parsed from job body, never inferred from title), location/remote eligibility, recency decay
- **Content-Marker Verification**: Guards against false-green and SSRF — a job is live ONLY when expected tokens appear AND no block markers present (with hop-by-hop redirect/IP validation and streaming byte caps)
- **SQLite WAL + FTS5 Cache**: `~/.cache/career-scout/career_scout.db` (`0700`/`0600` permissions) with `hit`/`stale`/`miss` semantics, `application_events` history, and zero-data-loss one-time import of legacy JSON caches
- **MCP Tools**: 15 tools exposed via stdio transport with `AppContext` lifespan DI and complete `ToolAnnotations`

## Installation

```bash
git clone <repo-url>
cd career-scout-mcp
uv sync
# Or install with optional browser/Scrapling adapters:
# pip install "career-scout-mcp[browser]"
```

Requires:
- Python 3.11+
- `markitdown` via pipx: `pipx install 'markitdown[all]'`
- Optional: `opencli` for browser-rendered pages, `mcporter` for Exa fallback

## Quick Start

```bash
# Start the MCP server (stdio transport)
uv run career-scout-mcp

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

## MCP Tools (15)

| Tool | Description |
|------|-------------|
| `find_jobs_for_resume` | One-shot pipeline: parse → search → rank → verify → re-score |
| `parse_resume_tool` | Extract structured profile from resume file (`profile_name`, `set_default` supported) |
| `search_jobs` | Search portals (or `local_only=True` SQLite FTS5 cache) with `only_new`, `limit`, `offset` |
| `rank_jobs_tool` | Score and rank job postings against a resume profile (includes structured `breakdown`) |
| `verify_jobs_tool` | SSRF-safe content-marker liveness check for job URLs |
| `get_job_details` | Load sanitized cached job details by canonical URL |
| `tailor_resume_for_job` | Compare a cached job against a resume profile for keyword gaps |
| `analyze_skill_gaps` | Read-only skill-gap frequency & per-currency/period salary insights over cached jobs |
| `source_health` | Check availability and status of job portals |
| `track_application` | Save or update a tracked application (`follow_up_at`, `next_action`, `profile_name`, `applied_at`) |
| `get_follow_ups` | List `overdue`, `due_soon`, and `stale_active` application reminders |
| `get_application_status` | List tracked applications with summary stats |
| `analyze_application_outcomes` | Stage conversion funnel, response/interview latency, and per-source/profile rates |
| `export_applications` | Atomic, formula-safe (`0600`) CSV or Markdown export of tracked applications |
| `generate_application_bundle` | Atomic zip of tailored resume/cover-letter markdown + `job_tracker.csv` |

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

## Career Intelligence & Honest Reporting

- **Multi-Profile Management**: Pass `profile_name` and `set_default` to `parse_resume_tool`; inspect saved profiles via `career://profiles`.
- **Skill Taxonomy Boundaries**: `skills.py` normalizes common aliases (`k8s` → `kubernetes`, `psql` → `postgresql`, `dotnet` → `.net`) with strict word boundaries so short tokens (`java` vs `javascript`, `go` vs `google`, `c` vs `css`/`c++`) do not cross-match.
- **Salary Insights**: `salary.py` extracts only explicitly disclosed compensation (structured fields, INR LPA, or currency-prefixed values), groups strictly by `(currency, period)`, and flags `low_sample_size: true` (omitting `median`) when `n < 3`. Missing salaries are never estimated.
- **Lifecycle Funnel & Safe Export**: SQLite v3 (`PRAGMA user_version = 3`) tracks `follow_up_at`, `next_action`, `profile_name`, and auto-stamped `applied_at`. `analyze_application_outcomes` computes unique-key stage funnels and median latency with `low_sample_size: true` when `n < 5` on `by_source`/`by_profile` (note: `salary.py` uses `n < 3` for compensation stats). `export_applications` writes atomically with `0600` permissions and neutralizes spreadsheet formula injection (OWASP CWE-1236) by prefixing `'` on cells starting with `=`, `+`, `-`, `@`, control whitespace, or full-width equivalents (note: Excel may strip the leading `'` if a user re-saves the CSV, and programmatic CSV readers should strip a leading `'` if raw strings are needed).

## Configuration (Environment Variables)

- `XDG_CACHE_HOME`: Overrides base cache directory (defaults to `~/.cache`).
- `CAREER_SCOUT_DB_PATH`: Overrides SQLite database path (defaults to `<cache_root>/career_scout.db`).
- `CAREER_SCOUT_BUNDLE_DIR`: Restricts `generate_application_bundle` output directory (defaults to `<cache_root>/bundles`).
- `CAREER_SCOUT_EXPORT_DIR`: Restricts `export_applications` output directory (falls back to `CAREER_SCOUT_BUNDLE_DIR`, then `<cache_root>/exports`).
- `CAREER_SCOUT_ATS_BOARDS_PATH`: Path to JSON config for Greenhouse/Lever/Ashby boards (defaults to `<cache_root>/ats_boards.json`).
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
└── server.py          # MCPServer with 15 tools & AppContext lifespan DI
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

- **SSRF & Redirects**: `verify.py` and `create_http_client()` set `trust_env=False` (ignoring `HTTP_PROXY`/`HTTPS_PROXY` env vars on untrusted fetches), `validate_public_http_url()` rejects non-HTTP(S) schemes, embedded credentials, non-canonical IPv4 literals (decimal/hex/octal/shortened via `socket.inet_aton`), loopback, RFC1918, link-local, and IPv4-mapped IPv6 addresses on every hop. **Residual caveats**: (1) a narrow DNS-rebinding TOCTOU window remains between pre-flight DNS validation and `httpx` socket connection because single-resolution IP pinning would require private `httpcore` transport internals; (2) opt-in Chromium/Scrapling workers validate only the initial URL pre-launch, while browser-followed redirects occur inside Chromium.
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
