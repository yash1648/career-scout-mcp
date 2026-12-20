# career-scout-mcp v1.0.0 — Stabilization & Production Readiness Progress

- **Baseline**: `12657ed` (`v0.8.0` published at `8d57367903e437bc237d8300eef41bbedd23be4f`)
- **Offline check**: `ruff check src tests` passing; `pytest -p asyncio -m "not e2e"` `426 passed, 9 skipped, 2 deselected, 3 failed` (the 3 failures in `tests/test_v080_document_security.py` are due to `HOME="$T"` hiding `~/.local/bin/markitdown`).

## Batches

- [x] **Batch 1**: Comprehensive architecture audit (`docs/audits/v1.0.0-architecture-audit.md`) + Critical/High fixes (`_resolve_safe_output_dir`, `appintel` `cache_root` forwarding, `CAREER_SCOUT_MARKITDOWN_PATH` / `PATH` fallback, `busy_timeout` on direct SQLite connections)
- [x] **Batch 2**: Comprehensive security & privacy audit (`docs/audits/v1.0.0-security-audit.md`) + hardening fixes (`weworkremotely.py` `lxml` XXE/DOCTYPE protection, offline dependency license audit)
- [x] **Batch 3**: Database integrity, migration (JSON + SQLite v3–v10), backup & restore workflow (`backup_database`, `restore_database`, `cli db backup/restore`, newer-schema rejection)
- [x] **Batch 4**: Market analytics performance optimization + 1K/10K/50K benchmark (`10K skill_demand=448.2ms`, `career_insights=492.2ms`, `company=310.0ms`, `50K ingest=11.18s`, `peak_rss=168.0MiB`)
- [x] **Batch 5**: Job discovery & source reliability audit + fault-injection tests (HTTP 429/403/404/500/503, timeouts, DNS, malformed JSON/XML, transient failure lifecycle, curated ATS provenance)
- [x] **Batch 6**: Search, ranking & eligibility correctness audit + adversarial regression tests (`50 passed, 5 skipped` in core/semantic suites + ambiguous tech & hard eligibility exclusions)
- [x] **Batch 7**: Semantic infrastructure stabilization audit + offline model tests (`10 passed, 9 skipped` in base env without `[semantic]`; `semantic_index.py` `busy_timeout=5000` + `.resolve()` hardened; pinned SHA-256/revision/bounds verified)
- [x] **Batch 8**: Scheduler & notification reliability audit + concurrent failure & accelerated 120-minute simulated soak tests (`test_v100_scheduler_soak.py`)
- [x] **Final**: Documentation, packaging verification, full regression suite, local commits (`v1.0.0` ready)
