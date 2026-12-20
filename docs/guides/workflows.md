# Practical Workflows

All examples below use synthetic data and verified `career-scout-mcp` MCP tools and CLI commands.

## 1. Students & Fresh Graduates

**Goal**: Find eligible internships, filter out senior/location-mismatched roles, inspect gaps, and draft tailored materials.

**Example MCP prompt**:
> Find software engineering internships suitable for a final-year computer science student in India. Exclude positions with incompatible experience requirements and separate confirmed matches from opportunities requiring eligibility review.

**Under the hood**:
1. `find_jobs_for_resume(resume_path="resume.md", query="software engineering intern", location="India", compact=True)` — parses the resume, searches enabled portals/ATS boards, deduplicates, and separates `recommended` (Tier A), `review_required` (Tier B), and `excluded` (Tier C).
2. `verify_jobs_tool(urls=[...])` — confirms listing liveness and distinct application URLs.
3. `manage_resume_versions(action="import", path="resume.md", activate=True)` -> `analyze_application_fit(job_url="...")` -> `prepare_application_documents(job_url="...", output_dir="...")`.

## 2. Experienced Developers

**Goal**: Benchmark market demand, evaluate fit for specific roles, and track applications with follow-up reminders.

**Example MCP prompt**:
> Search remote Python and PostgreSQL backend roles, summarize top skill demand and salary quartiles for backend engineers in our local corpus, and track the top match as applied with a 7-day follow-up.

**Under the hood**:
1. `search_jobs(query="python postgresql backend", location="remote", limit=20)`
2. `get_market_intelligence(role="backend engineer", top_n=15)`
3. `track_application(url="...", title="...", company="...", source="...", status="applied", follow_up_at="2026-12-27T09:00:00Z", next_action="Follow up with hiring team")`
4. `get_follow_ups()` / `export_applications(format="csv")`.

## 3. Proactive Job Seekers

**Goal**: Save searches and run the local monitoring worker explicitly to detect new or changed matches without duplicate alerts.

```bash
# 1. Register a saved search (minimum interval: 15 minutes)
career-scout-mcp searches add --name "python-remote" --query "python fastapi" --location "remote" --interval 60

# 2. Run a single due check or start the foreground worker
career-scout-mcp monitor run-once
# or: career-scout-mcp monitor start --interval 30

# 3. Inspect outbox notifications and digest
career-scout-mcp notifications list
career-scout-mcp digest build --period daily
```

> Monitoring runs **only** while `monitor start` (or `monitor run-once`) is explicitly invoked; the MCP stdio server never starts background polling on its own.

## 4. Privacy-Conscious & Offline Users

**Goal**: Operate strictly on locally cached jobs, Markdown resumes, and optional offline ONNX embeddings with zero outbound network calls.

1. Query locally cached jobs only: `search_jobs(query="python", local_only=True, limit=20)`.
2. Inspect local market & company analytics: `get_market_intelligence()` and `get_company_intelligence()`.
3. Import plain-text/Markdown resumes (`manage_resume_versions`) and generate offline application bundles (`prepare_application_documents`).
4. Optionally enable pre-prepared local CPU ONNX retrieval (`CAREER_SCOUT_SEMANTIC=1` after explicit `prepare_model`) — candidate embeddings are never written to `job_embeddings`.
