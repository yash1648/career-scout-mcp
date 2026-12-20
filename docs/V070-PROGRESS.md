# v0.7.0 progress

- Verified clean local master at `cd3012f` and public release commit `6aec742` in the local object store.
- Profiled cold ingestion. Added a partial expression index for closed-job identity and bounded feature reuse. Single-pass analytical consumers now stream SQLite records. Fixed career insights for profiles without location evidence.
- Comparing isolated SQLite workloads against the v0.6.0 implementation. Existing targeted storage, market, monitoring, and deduplication tests passed.
- Verified the repost query plan changed from a full scan to a partial-index lookup. Isolated 50K ingestion completed in 20 s at ~42 MiB RSS on the synthetic workload. Analytical latency/memory are still above targets at scale.
- Selected the official quantized BGE-small-en-v1.5 export with direct CPU ONNX Runtime. Verified both pinned artifacts and confirmed local 384-dimensional inference.
- Added transactional SQLite v9 migration for the job-only vector index, content invalidation, and an index generation counter.
- Shipped deterministic hybrid fusion and evidence explanations, natural-language search, similar-job discovery, structured candidate matching, and explicit CLI/MCP index actions. Snapshot comparison verified the 23 legacy MCP input schemas and annotations against `cd3012f`.
- Froze judgments before model retrieval in `468c349`. Evaluated all four modes with actual ONNX vectors. Semantic and hybrid improved nDCG in this small author-labeled corpus, with no observed new-mode hard eligibility violations. Independent human labels were unavailable. Dense false-positive rates remain high, so the feature stays experimental and opt-in.
- Completed real-model indexing at 1K and 10K. The 10K run resumed after a process deadline without losing committed rows. Warm semantic and hybrid medians were 168 and 228 ms. The base 50K workload peaked at 44.3 MiB for ingestion and 290.6 MiB for career analytics. The isolated 10K analytical latency targets were missed.
- Pinned official model preparation succeeded over the validated download path. Verified separate clean base and semantic installations, SQLite v8 migration rollback, and offline real-model inference. Performance and relevance evidence is linked from the semantic guide.
- Post-commit isolated regression runs passed in both environments. Base passed 365 tests with four optional numeric cases skipped. The semantic environment passed 365 tests with five environment-dependent skips, including the execution of the pinned real-model test. The dedicated semantic suite passed all ten cases when the model was prepared. Packaging produced a wheel and source distribution at version 0.7.0 without runtime databases or model files.

## Publication validation

- Traced the historical graduate query violation to an ignored explicit “Requires 3+ years” minimum. Shared rank eligibility now applies the requirement and retains missing experience for review. Cached confirmed closures and known application URLs are filtered. Pipeline regression exercised MCP stdio and CLI across deterministic and experimental modes.
- Froze a separate developer-authored 24-query, 122-posting challenge and ran all four modes with the actual model. No annotated hard eligibility or unknown-tier violations were observed. Missing and partial index fallback modes were verified, and the original holdout was preserved.
- Independently matched the ONNX SHA-256 to the upstream LFS pointer and verified the tokenizer against its pinned Git blob. Inspected the graph without loading external data and found no external tensors. The prepared model passed in an OS network namespace with network access disabled.
- The isolated all-extras offline validation passed 371 tests, with two live cases deselected. Public release validation uses the separately reviewed tree based on origin/main.
