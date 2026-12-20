# MCP Tool, Resource, and Prompt Reference

Verified against `career-scout-mcp` v1.0.0 (`33` tools, `3` static resources, `1` resource template, `4` prompts).

## Discovery, Ranking & Verification

### `find_jobs_for_resume`

One-shot pipeline: parse resume → search portals → rank by fit → verify liveness

- **Annotations**: `read_only=False`, `destructive=False`, `open_world=True`
- **Network**: May perform outbound HTTP/ATS requests (unless `local_only=True`).
- **Parameters**:
  - `resume_path` (string, required): Path to resume file (PDF, DOCX, MD, TXT)
  - `query` (string, optional, default `'java spring boot'`): Search query for job portals
  - `max_age_days` (integer, optional, default `14`): Maximum age of job postings in days
  - `min_score` (number, optional, default `40.0`): Minimum fit score to include
  - `limit` (integer, optional, default `10`): Maximum number of results to return
  - `include_optional_sources` (boolean, optional, default `False`): Include optional browser sources and verification fallback
  - `include_web_search` (boolean, optional, default `True`): Include Exa multi-platform web discovery (LinkedIn, Cutshort, Indeed, Wellfound, Glassdoor, Shine, TimesJobs, ATS boards)
  - `location` (string | null, optional, default `None`): Optional target city or 'remote' to focus portal queries
  - `compact` (boolean, optional, default `False`): Omit raw search jobs and ranking exclusions; keep confirmed jobs and diagnostics
  - `experience_max` (integer | null, optional, default `None`): Filter portal-side to postings at or below this many years (0 = fresher)
  - `since_last_run` (boolean, optional, default `False`): Only return postings not seen in previous searches
  - `include_undated` (boolean, optional, default `True`): Keep undated postings when filtering by max_age_days
  - `strict_query` (boolean, optional, default `True`): Filter out off-topic postings from unfiltered feeds using query keywords

### `parse_resume_tool`

Extract structured profile from resume file (PDF, DOCX, MD, TXT)

- **Annotations**: `read_only=False`, `destructive=False`, `open_world=False`
- **Network**: Local only (no external network requests).
- **Parameters**:
  - `resume_path` (string, required): Path to resume file
  - `cache_dir` (string | null, optional, default `None`): Cache directory (defaults to ~/.cache/career-scout)
  - `profile_name` (string, optional, default `'default'`): Logical profile name for multi-profile management
  - `set_default` (boolean, optional, default `True`): Mark this profile as the default active profile

### `search_jobs`

Search all working job portals (12+ Indian, startup, remote, and ATS boards) sorted latest-first

- **Annotations**: `read_only=False`, `destructive=False`, `open_world=True`
- **Network**: May perform outbound HTTP/ATS requests (unless `local_only=True`).
- **Parameters**:
  - `query` (string, optional, default `'java spring boot'`): Search query
  - `filters` (object | null, optional, default `None`): Optional filters per portal
  - `location` (string | null, optional, default `None`): Optional target city or 'remote'
  - `max_age_days` (integer | null, optional, default `None`): Only include postings from the last N days (when dated)
  - `include_undated` (boolean, optional, default `True`): Keep undated postings (sorted after dated postings) when filtering by age
  - `include_web_search` (boolean, optional, default `True`): Include Exa multi-platform web discovery (LinkedIn, Cutshort, Indeed, Wellfound, Glassdoor, Shine, TimesJobs, ATS boards)
  - `include_optional` (boolean, optional, default `False`): Include the Naukri, Foundit, Bayt and OpenCLI browser sources
  - `strict_query` (boolean, optional, default `True`): Filter out off-topic postings from unfiltered feeds using query keywords
  - `since_last_run` (boolean, optional, default `False`): Only return postings not seen in previous searches
  - `only_new` (boolean, optional, default `False`): Alias for since_last_run: only return postings not seen in previous searches
  - `local_only` (boolean, optional, default `False`): Query the local SQLite FTS5 cache instead of hitting live portals
  - `limit` (integer | null, optional, default `None`): Optional maximum number of results to return
  - `offset` (integer, optional, default `0`): Optional offset for paginated results
  - `compact` (boolean, optional, default `False`): Omit the job list; keep totals and source diagnostics

### `rank_jobs_tool`

Score and rank job postings against a resume profile

- **Annotations**: `read_only=True`, `destructive=False`, `open_world=False`
- **Network**: Local only (no external network requests).
- **Parameters**:
  - `profile` (any, required): Resume profile to rank against
  - `jobs` (array, required): Job postings to rank
  - `max_age_days` (integer, optional, default `14`)
  - `min_score` (number, optional, default `40.0`)

### `verify_jobs_tool`

Content-marker liveness check for job URLs (guards against false-green)

- **Annotations**: `read_only=False`, `destructive=False`, `open_world=True`
- **Network**: May perform outbound HTTP/ATS requests (unless `local_only=True`).
- **Parameters**:
  - `urls` (array | null, optional, default `None`): Job URLs without posting data
  - `jobs` (array | null, optional, default `None`): Full JobPosting objects (preferred over URLs alone)
  - `concurrency` (integer, optional, default `5`)

### `get_job_details`

Load full job details (4096-char description, skills, verification, apply URL) from cache

- **Annotations**: `read_only=True`, `destructive=False`, `open_world=False`
- **Network**: Local only (no external network requests).
- **Parameters**:
  - `canonical_url` (string, required): Canonical URL of the job (from search results)

### `source_health`

Check availability and status of all job portals

- **Annotations**: `read_only=True`, `destructive=False`, `open_world=True`
- **Network**: May perform outbound HTTP/ATS requests (unless `local_only=True`).
- **Parameters**:
  - `include_optional` (boolean, optional, default `False`): Also probe Exa and optional browser sources

### `manage_ats_boards`

Discover supported ATS boards on a company website or list/enable/disable registered boards

- **Annotations**: `read_only=False`, `destructive=False`, `open_world=True`
- **Network**: May perform outbound HTTP/ATS requests (unless `local_only=True`).
- **Parameters**:
  - `action` (string, optional, default `'list'`): Action: 'discover' from company_url, 'list' registered boards, or 'enable'/'disable' a board
  - `company_url` (string | null, optional, default `None`): Company website or careers URL (required when action='discover')
  - `company_name` (string | null, optional, default `None`): Optional company display name for discovered boards
  - `provider` (string | null, optional, default `None`): ATS provider (required for enable/disable)
  - `board_token` (string | null, optional, default `None`): ATS board slug/token (required for enable/disable)

## Career Management & Bundles

### `analyze_skill_gaps`

Analyze missing skills across cached jobs against a resume profile, plus disclosed salary insights

- **Annotations**: `read_only=True`, `destructive=False`, `open_world=False`
- **Network**: Local only (no external network requests).
- **Parameters**:
  - `query` (string | null, optional, default `None`): Optional FTS5 query to scope cached jobs
  - `location` (string | null, optional, default `None`): Optional location filter (e.g. 'remote' or 'india')
  - `profile_name` (string | null, optional, default `None`): Optional named profile (defaults to active default profile)
  - `limit` (integer, optional, default `50`): Maximum cached jobs to analyze

### `track_application`

Save or update a job application in the local tracker (~/.cache/career-scout/applications)

- **Annotations**: `read_only=False`, `destructive=False`, `open_world=False`
- **Network**: Local only (no external network requests).
- **Parameters**:
  - `canonical_url` (string, required): Canonical URL of the job posting
  - `title` (string, required): Job title
  - `source` (string, optional, default `'unknown'`): Portal name (e.g. naukri, linkedin, instahyre)
  - `company` (string, optional, default `''`): Company name
  - `status` (string, optional, default `'saved'`): Status: new, saved, applied, acknowledged, assessment, interview, offer, rejected, ghosted, dismissed
  - `notes` (string, optional, default `''`): Optional notes (e.g. interview stage, follow-up date)
  - `follow_up_at` (string | null, optional, default `None`): Optional ISO-8601 follow-up date/datetime (normalized to UTC)
  - `next_action` (string | null, optional, default `None`): Optional bounded next action note (max 500 chars)
  - `profile_name` (string | null, optional, default `None`): Optional resume profile name used for this application

### `get_application_status`

List tracked job applications with response/interview/ghosted (21+ days) summary stats

- **Annotations**: `read_only=True`, `destructive=False`, `open_world=False`
- **Network**: Local only (no external network requests).
- **Parameters**:
  - `status` (string | null, optional, default `None`): Optional status filter (e.g. applied, interview, rejected)

### `get_follow_ups`

List overdue follow-ups, upcoming follow-ups, and stale active applications

- **Annotations**: `read_only=True`, `destructive=False`, `open_world=False`
- **Network**: Local only (no external network requests).
- **Parameters**:
  - `due_within_days` (integer, optional, default `7`): Include follow-ups due within N days
  - `stale_after_days` (integer, optional, default `7`): Flag active applications untouched for N+ days

### `export_applications`

Export tracked applications to CSV (formula-safe) or Markdown table in a safe local directory

- **Annotations**: `read_only=False`, `destructive=True`, `open_world=False`
- **Network**: Local only (no external network requests).
- **Parameters**:
  - `format` (string, optional, default `'csv'`): Export format: 'csv' or 'markdown'
  - `output_dir` (string | null, optional, default `None`): Optional output directory within CAREER_SCOUT_EXPORT_DIR / cache root
  - `filename` (string | null, optional, default `None`): Optional basename (e.g. 'tracker.csv' or 'tracker.md'); no slashes or '..'

### `generate_application_bundle`

Generate tailored ATS-aligned resume & cover letter files per job, job_tracker.csv, and bundle into a zip

- **Annotations**: `read_only=False`, `destructive=True`, `open_world=False`
- **Network**: Local only (no external network requests).
- **Parameters**:
  - `canonical_urls` (array, required): List of canonical job URLs (from search/find results) to bundle
  - `resume_path` (string | null, optional, default `None`): Optional path to resume file; uses latest cached profile if omitted
  - `output_dir` (string | null, optional, default `None`): Output directory for the zip bundle (defaults to ~/.cache/career-scout/bundles)

### `tailor_resume_for_job`

Generate a resume tailoring report by comparing a job posting with a resume profile

- **Annotations**: `read_only=True`, `destructive=False`, `open_world=False`
- **Network**: Local only (no external network requests).
- **Parameters**:
  - `canonical_url` (string, required): Canonical URL of the job (from search results)
  - `resume_path` (string | null, optional, default `None`): Path to resume file (PDF, DOCX, MD, TXT). Uses latest cached resume if not provided.

### `analyze_application_outcomes`

Diagnose response/interview/rejection patterns across platforms and recommend strategy adjustments

- **Annotations**: `read_only=True`, `destructive=False`, `open_world=False`
- **Network**: Local only (no external network requests).

## Proactive Monitoring & Notifications

### `manage_saved_searches`

Create, list, pause, resume, enable, disable, delete, or inspect persistent saved searches and monitoring runs.

- **Annotations**: `read_only=False`, `destructive=False`, `open_world=False`
- **Network**: Local only (no external network requests).
- **Parameters**:
  - `action` (string, optional, default `'list'`): Saved search management action
  - `name` (string | null, optional, default `None`): Unique saved search name
  - `query` (string | null, optional, default `None`): Search query string
  - `location` (string | null, optional, default `None`): Optional target location
  - `profile_name` (string, optional, default `'default'`): Associated resume profile name
  - `interval_minutes` (integer, optional, default `360`): Monitoring interval in minutes (>= 15)
  - `min_score` (number, optional, default `0.0`): Minimum fit score
  - `include_review_required` (boolean, optional, default `False`): Track review-required (unknown eligibility) opportunities
  - `initial_digest` (boolean, optional, default `False`): Emit alerts on the first baseline run (default False)

### `run_monitoring_check`

Explicitly run due saved searches (or a named saved search) once and emit local notifications/reminders.

- **Annotations**: `read_only=False`, `destructive=False`, `open_world=True`
- **Network**: May perform outbound HTTP/ATS requests (unless `local_only=True`).
- **Parameters**:
  - `search_name` (string | null, optional, default `None`): Optional saved search name; runs all due searches if omitted
  - `generate_digest` (boolean, optional, default `False`): Also generate a daily digest after checking

### `manage_notifications`

Read local notification inbox, update alert status, generate daily/weekly digests, or configure quiet hours and desktop notifications.

- **Annotations**: `read_only=False`, `destructive=False`, `open_world=False`
- **Network**: Local only (no external network requests).
- **Parameters**:
  - `action` (string, optional, default `'list'`): Notification inbox or preference action
  - `notification_id` (string | null, optional, default `None`): Target notification ID
  - `status` (string | null, optional, default `None`): Optional status filter for action='list'
  - `period` (string, optional, default `'daily'`): Digest period for action='digest'
  - `desktop_enabled` (boolean | null, optional, default `None`): Enable/disable optional Linux notify-send alerts
  - `quiet_hours_start` (string | null, optional, default `None`): Quiet hours start in HH:MM (24h)
  - `quiet_hours_end` (string | null, optional, default `None`): Quiet hours end in HH:MM (24h)
  - `timezone_name` (string | null, optional, default `None`): IANA timezone name (e.g. 'Asia/Kolkata', 'UTC')
  - `digest_frequency` (string | null, optional, default `None`): Preferred digest cadence

## Career & Market Intelligence

### `get_market_intelligence`

Analyze skill demand, salary distributions, and geographic/role/work-mode breakdowns over locally cached jobs (zero network calls).

- **Annotations**: `read_only=True`, `destructive=False`, `open_world=False`
- **Network**: Local only (no external network requests).
- **Parameters**:
  - `role` (string | null, optional, default `None`): Optional role or skill cohort filter
  - `location` (string | null, optional, default `None`): Optional city/region filter
  - `country` (string | null, optional, default `None`): Optional country filter (e.g. 'India')
  - `seniority` (string | null, optional, default `None`): Optional seniority filter: intern, fresher, senior, mid_or_unspecified
  - `employment_type` (string | null, optional, default `None`): Optional employment type filter: internship, contract, part_time, full_time
  - `remote_only` (boolean, optional, default `False`): Restrict cohort to remote-compatible roles
  - `top_n` (integer, optional, default `20`): Top skills to return

### `get_career_insights`

Compute personalized skill coverage, learning priorities, transferable/complementary skills, and what-if simulations for a profile.

- **Annotations**: `read_only=True`, `destructive=False`, `open_world=False`
- **Network**: Local only (no external network requests).
- **Parameters**:
  - `profile_name` (string, optional, default `'default'`): Saved resume profile name
  - `role` (string | null, optional, default `None`): Optional role cohort filter
  - `location` (string | null, optional, default `None`): Optional location cohort filter
  - `country` (string | null, optional, default `None`): Optional country filter
  - `top_n` (integer, optional, default `10`): Top learning priorities to return

### `get_company_intelligence`

Analyze observed company hiring activity, closures, reposts, internships, and source provenance locally.

- **Annotations**: `read_only=True`, `destructive=False`, `open_world=False`
- **Network**: Local only (no external network requests).
- **Parameters**:
  - `role` (string | null, optional, default `None`): Optional role cohort filter
  - `location` (string | null, optional, default `None`): Optional location cohort filter
  - `country` (string | null, optional, default `None`): Optional country filter
  - `top_n` (integer, optional, default `25`): Maximum companies to return

### `manage_market_snapshots`

Create idempotent historical market snapshots, analyze comparable trends, list snapshots, or export safe Markdown/CSV reports.

- **Annotations**: `read_only=False`, `destructive=False`, `open_world=False`
- **Network**: Local only (no external network requests).
- **Parameters**:
  - `action` (string, optional, default `'trends'`): Snapshot or report action
  - `period_type` (string, optional, default `'daily'`): Snapshot period granularity
  - `role` (string | null, optional, default `None`): Optional role cohort filter
  - `location` (string | null, optional, default `None`): Optional location cohort filter
  - `country` (string | null, optional, default `None`): Optional country filter
  - `export_filename` (string | null, optional, default `None`): Relative filename inside bundle dir for action='export'
  - `export_format` (string, optional, default `'markdown'`): Export format for action='export'

## Optional Semantic Retrieval (Experimental)

### `get_semantic_status`

Check local semantic availability without starting inference.

- **Annotations**: `read_only=True`, `destructive=False`, `open_world=False`
- **Network**: Local only (no external network requests).
- **Parameters**:
  - `component` (string, optional, default `'index'`)

### `build_semantic_index`

Generate a bounded batch of local job embeddings using an already prepared model.

- **Annotations**: `read_only=False`, `destructive=False`, `open_world=False`
- **Network**: Local only (no external network requests).
- **Parameters**:
  - `max_batches` (integer, optional, default `100`)

### `search_semantic_jobs`

Search only cached jobs, optionally using local vectors and candidate evidence.

- **Annotations**: `read_only=True`, `destructive=False`, `open_world=False`
- **Network**: Local only (no external network requests).
- **Parameters**:
  - `query` (string, optional, default `''`)
  - `mode` (string, optional, default `'hybrid'`)
  - `profile` ({'$ref': '#/$defs/ResumeProfile'} | null, optional, default `None`): Optional in-memory structured candidate evidence
  - `constraints` ({'$ref': '#/$defs/SearchConstraints'} | null, optional, default `None`)
  - `limit` (integer, optional, default `20`)

### `find_similar_jobs`

Find open alternatives to a cached posting without fetching its URL.

- **Annotations**: `read_only=True`, `destructive=False`, `open_world=False`
- **Network**: Local only (no external network requests).
- **Parameters**:
  - `job_url` (string, required)
  - `mode` (string, optional, default `'hybrid'`)
  - `profile` ({'$ref': '#/$defs/ResumeProfile'} | null, optional, default `None`)
  - `constraints` ({'$ref': '#/$defs/SearchConstraints'} | null, optional, default `None`)
  - `limit` (integer, optional, default `20`)

## Application Intelligence & Evidence

### `manage_resume_versions`

Import, list, inspect, select, compare, correct or remove resume versions.

- **Annotations**: `read_only=False`, `destructive=True`, `open_world=False`
- **Network**: Local only (no external network requests).
- **Parameters**:
  - `action` (string, required)
  - `path` (string | null, optional, default `None`)
  - `resume_id` (integer | null, optional, default `None`)
  - `second_resume_id` (integer | null, optional, default `None`)
  - `preparation_id` (integer | null, optional, default `None`)
  - `display_name` (string | null, optional, default `None`)
  - `activate` (boolean, optional, default `False`)
  - `replace` (boolean, optional, default `False`)
  - `evidence_ids` (array | null, optional, default `None`)
  - `evidence_value` (string | null, optional, default `None`)
  - `confirm` (boolean, optional, default `False`)

### `analyze_application_fit`

Map job requirements to resume evidence and explain application readiness.

- **Annotations**: `read_only=True`, `destructive=False`, `open_world=False`
- **Network**: Local only (no external network requests).
- **Parameters**:
  - `job_url` (string | null, optional, default `None`)
  - `job_description` (string | null, optional, default `None`)
  - `resume_id` (integer | null, optional, default `None`)
  - `include_semantic` (boolean, optional, default `False`)

### `diagnose_and_plan_resume`

Run deterministic resume diagnostics and produce a traceable tailoring plan.

- **Annotations**: `read_only=True`, `destructive=False`, `open_world=False`
- **Network**: Local only (no external network requests).
- **Parameters**:
  - `job_url` (string | null, optional, default `None`)
  - `job_description` (string | null, optional, default `None`)
  - `resume_id` (integer | null, optional, default `None`)
  - `include_semantic` (boolean, optional, default `False`)

### `prepare_application_documents`

Draft an evidence-based cover letter and optionally export a safe bundle.

- **Annotations**: `read_only=False`, `destructive=False`, `open_world=False`
- **Network**: Local only (no external network requests).
- **Parameters**:
  - `job_url` (string | null, optional, default `None`)
  - `job_description` (string | null, optional, default `None`)
  - `resume_id` (integer | null, optional, default `None`)
  - `motivation` (string | null, optional, default `None`)
  - `candidate_name` (string | null, optional, default `None`)
  - `output_dir` (string | null, optional, default `None`)
  - `overwrite` (boolean, optional, default `False`)
  - `include_semantic` (boolean, optional, default `False`)

### `prepare_interview_kit`

Generate deterministic practice questions, STAR templates and gap prompts.

- **Annotations**: `read_only=True`, `destructive=False`, `open_world=False`
- **Network**: Local only (no external network requests).
- **Parameters**:
  - `job_url` (string | null, optional, default `None`)
  - `job_description` (string | null, optional, default `None`)
  - `resume_id` (integer | null, optional, default `None`)
  - `include_semantic` (boolean, optional, default `False`)

### `summarize_application_outcomes`

Summarise tracked application history without treating pending as rejected.

- **Annotations**: `read_only=True`, `destructive=False`, `open_world=False`
- **Network**: Local only (no external network requests).
- **Parameters**:
  - `period_days` (integer | null, optional, default `None`)

## Static Resources

- `career://sources` — Configured core, web-search, optional, and ATS board sources (no secrets or paths).
- `career://applications` — Summary status counts and latest tracked applications from SQLite.
- `career://profiles` — Summary of cached resume profiles (names, skill counts, default flag; no raw text or paths).

## Resource Templates

- `career://jobs/{job_id}` — Single cached job posting by 64-hex cache key (sanitized, 4096-char cap).

## Prompts

- `discover_and_shortlist` (args: `resume_path`, `query`, `location`) — Run the end-to-end discovery, verification, and tailoring workflow for a resume.
- `application_followup_check` (args: none) — Review tracked applications, ghosted roles, and outcome patterns.
- `skill_gap_review` (args: `query`, `location`) — Review missing skills and disclosed salary insights across cached jobs.
- `application_writing_review` (args: `evidence_json`, `draft`, `target_role`) — Review an evidence-grounded draft without inventing candidate facts.
