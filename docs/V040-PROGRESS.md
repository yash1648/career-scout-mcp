# career-scout-mcp v0.4.0 Implementation Progress

Baseline: `master` @ `8fdb02a` (v0.3.0 published @ `02a1886`, 318 offline tests passed, 16 MCP tools, 7 ATS providers, SQLite v4).

- [x] **Batch 1**: Source expansion (`hasjob`, `python_org_rss`, `rippling`, `breezy` ATS providers) + fixtures & tests (`22 passed`)
- [x] **Batch 2**: SQLite v5 migration, `source_sync_state`, extended `ats_registry`, curated opt-in company registry & resumable validation script (`8 passed`)
- [x] **Batch 3**: Intelligent deterministic source router (`source_router.py`, `5 passed`)
- [x] **Batch 4**: Incremental discovery, conditional HTTP (ETag/Last-Modified/304), TTL caching, rate limits, & performance targets (`4 passed`)
- [x] **Batch 5**: Direct career-page discovery (Rippling/Breezy detection, full `JobPosting` JSON-LD, bounded sitemap discovery, safe XML, `16 passed`)
- [ ] **Batch 6**: End-to-end search pipeline integration & MCP backward compatibility
- [x] **Batch 7**: Paired v0.3.0 vs v0.4.0 benchmark & quality validation (`docs/benchmarks/v0.4.0-benchmark.md`)
- [x] **Batch 8**: Release hardening (version `0.4.0`, packaging, clean install, stdio, docs, changelog)
- [x] **Batch 9**: Audit & coherent local commits on `master` (no push/tag/publish)
