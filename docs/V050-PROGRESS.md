# career-scout-mcp v0.5.0 Implementation Progress

Baseline: `master` @ `5ede9e5` (v0.4.0 published @ `a4a3f5b`, 345 offline tests passed, 16 MCP tools, 9 ATS providers, SQLite v5).

- [x] **Batch 1**: Architecture & feasibility (standalone CLI worker, lightweight MCP server, optional user systemd unit)
- [x] **Batch 2**: SQLite v6 migration (`saved_searches`, `monitoring_runs`, `scheduler_leases`, `search_observations`, `notification_outbox`, `notification_attempts`, `notification_preferences`)
- [x] **Batch 3**: Persistent monitoring scheduler (`monitor.py`: due-search selection, expiring leases, run-once/continuous, backoff+jitter, graceful shutdown)
- [x] **Batch 4**: Opportunity change detection (first-run baseline vs new, material change, reposts, confirmed closures, newly eligible)
- [x] **Batch 5**: Notification outbox, digests, quiet hours, `notify-send` (safe argv, no shell)
- [x] **Batch 6**: Coherent MCP tools (19 total, preserving all 16 v0.4.0 schemas), CLI subcommands, optional systemd example
- [x] **Batch 7**: Reliability, security & concurrency tests (`353 passed, 2 deselected`, Ruff clean)
- [x] **Batch 8**: Benchmarking & acceptance (`docs/benchmarks/v0.5.0-benchmark.md`)
- [x] **Batch 9**: Release hardening (`0.5.0`, packaging, clean install, stdio, CLI, docs, CHANGELOG)
- [x] **Batch 10**: Audit & coherent local commits on `master` (no push/tag/publish)
