# career-scout-mcp v0.6.0 Implementation Progress

Baseline: `master` @ `61b3b3e` (v0.5.0 published @ `4b2592f`, 353 offline tests passed, 19 MCP tools, SQLite v6).

- [x] **Batch 1**: Architecture & statistical methodology (cohorts, sample-size/window/limitations, SQLite v7 design)
- [x] **Batch 2**: Skill demand intelligence (canonical frequency, required vs preferred, co-occurrence, stacks, emerging/declining)
- [x] **Batch 3**: Personalized career intelligence (cohort coverage, learning priorities, transferable skills, what-if simulation)
- [x] **Batch 4**: Salary intelligence (quartiles, annualization assumptions, currency/period separation, low-sample suppression)
- [x] **Batch 5**: Company hiring intelligence (conservative identity, openings, closures, reposts, provenance)
- [x] **Batch 6**: SQLite v8 (`market_snapshots`, `job_skill_features` precomputed cache + resumable backfill)
- [x] **Batch 7**: Geographic & role intelligence (country/India/remote-vs-onsite/seniority/eligibility-preserving)
- [x] **Batch 8**: MCP tools (23 total), CLI `intelligence` subcommands, & formula-safe CSV/Markdown report exports
- [x] **Batch 9**: Correctness, reliability & security tests (`360 passed, 2 deselected`, Ruff clean)
- [x] **Batch 10**: Benchmarks at 1k, 10k, and 50k unique jobs (`docs/benchmarks/v0.6.0-benchmark.md`)
- [x] **Batch 11**: Release hardening (`0.6.0`, packaging, clean install, stdio, CLI, docs, CHANGELOG)
- [x] **Batch 12**: Audit & coherent local commits on `master` (no push/tag/publish)
