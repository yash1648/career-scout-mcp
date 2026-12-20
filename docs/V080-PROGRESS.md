# v0.8.0 Progress

Status legend: `done` / `in progress` / `pending`.

| Batch | Scope | Status |
|---|---|---|
| 1 | Architecture and capability audit | done |
| 2 | Resume ingestion and structured evidence | done |
| 3 | Resume version management | done |
| 4 | Requirement extraction and evidence matching | done |
| 5 | Application readiness and prioritization | done |
| 6 | ATS-oriented resume diagnostics | done |
| 7 | Evidence-based resume tailoring | done |
| 8 | Cover letters and document bundles | done |
| 9 | Interview preparation | done |
| 10 | Application outcome intelligence | done |
| 11 | Optional semantic application matching | done |
| 12 | MCP and CLI integration | done |
| 13 | Correctness, privacy, security | done |
| 14 | Evaluation and benchmarking | done |
| 15 | Release hardening | done |
| 16 | Local commits | done |

## Baseline verified

- Public v0.7.0 commit: `4d3fa0c2e67a30eb42dc761c70eaa3d08dc4f99e`.
- Local master: `4cfaa34` (post-release fixes, v0.7.0-era).
- SQLite schema: v9. 27 MCP tools, 3 resources, 3 prompts.
- Existing reuse points: `resume.convert_document`, `skills.extract_skills_from_text`,
  `skills.extract_experience_range`, `store` application tracking,
  `semantic_backend.get_backend`, `market_intelligence`.

## Design decisions

- New subpackage `career_scout.appintel` rather than competing modules.
- SQLite v10 adds three additive tables (`resume_documents`, `resume_evidence`,
  `application_preparations`); no existing table or column changes.
- Extracted resume text is stored (bounded), original document binaries are not.
- Evidence identity is a deterministic SHA-256 prefix over kind, value and source
  location, so every generated statement can cite a stable evidence ID.
- Employment duration uses a union of month intervals; partial dates produce a
  min/max range and are never promoted to exact dates.

## Final validation evidence

### Privacy and retention

- Original document binaries are not copied; only bounded, contact-redacted text
  and evidence are stored.
- Structured JSON values, excerpts and string metadata now pass through the same
  contact redaction as plain text.
- Filesystem source paths are no longer stored for new imports and are no longer
  returned by MCP responses.
- `application_preparations` stores a manifest only (file names, bytes, hard
  eligibility, priority) and is independently removable through
  `resume remove-preparation` / the MCP `remove-preparation` action.
- Deleting a resume cascades its evidence, leaves preparation history with a
  null document reference, and never deletes application history.
- `job_embeddings` remains job-only; candidate embeddings are never persisted.
- WAL, backups, free pages and secure-erasure limits remain documented in
  `docs/resume-import-privacy.md`.

### Document security

- Synthetic PDF, DOCX and external-reference fixtures run under an isolated
  network namespace (`bwrap --unshare-net`): 7 passed.
- DOCX archives are now structurally validated (`word/document.xml` and
  `[Content_Types].xml` required, encrypted archives refused) before the
  optional converter runs, so malformed archives fail with `DOCX_INVALID`
  instead of producing garbage text.

### Actual-model semantic matching

- Prepared v0.7.0 BGE-small-en-v1.5 artifacts reused; nothing downloaded.
- Offline (isolated network namespace): `tests/test_v070_semantic.py` plus
  `tests/test_v080_semantic_application.py` = 19 passed, including the pinned
  model inference and the four formerly skipped numerical tests.
- Warm application matching: median 80.38 ms (min 76.47, max 83.47), peak RSS
  154.1 MiB including the model.
- Hints never changed a status or a hard-eligibility verdict; no candidate
  artifacts were written.

### Frozen grounding challenge

- 22 additional synthetic cases, labels frozen in
  `benchmarks/fixtures/v080_grounding_challenge.json`.
- Precision 0.985, recall 1.000, present skills 24/24, absent unknown 6/6,
  wrong matches 0, confirmed missing 0, unsupported claims 0, hard mismatches 0,
  readiness overrides 0, fabricated phrases 0.
- MCP, CLI and direct analysis agreed on hard eligibility.
- No independent human validation is claimed.

### Compatibility

- All 27 legacy MCP tool names, input schemas and annotations are byte-identical
  to the v0.7.0 tag (compared by dumping both servers).
- 3 legacy resources and 1 legacy resource template are identical.
- 3 legacy prompts preserved; `application_writing_review` added.

### Test selection

- 4 skipped in the base environment: semantic-extra numerical tests in
  `test_v070_semantic.py` (no numpy/onnxruntime/tokenizers in the base venv).
  They pass in the semantic environment.
- 3 originally deselected: two live network E2E tests
  (`test_e2e_resume.py`) and one actual-model inference test that requires
  prepared artifacts. The actual-model test passes offline when artifacts are
  provided. The live network E2E tests were not run (they need the public
  internet and are unrelated to application intelligence).
- 4 new actual-model tests are deselected by default and pass in the semantic
  environment.
