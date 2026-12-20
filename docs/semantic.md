# Local semantic retrieval

Semantic retrieval is an experimental opt-in in v0.7.0. The existing search, rank, and monitoring commands retain their existing defaults. Semantic search covers jobs already in the SQLite cache.

## Install and prepare

```sh
pip install 'career-scout-mcp[semantic]'
career-scout-mcp semantic prepare
career-scout-mcp semantic status
export CAREER_SCOUT_SEMANTIC=1
career-scout-mcp semantic build --max-batches 100
career-scout-mcp semantic index-status
career-scout-mcp semantic search --mode hybrid 'Python API development'
career-scout-mcp semantic search --mode semantic --remote-only --location India 'maintain cloud services'
career-scout-mcp semantic similar 'https://example.org/jobs/an-existing-cached-job'
```

From a checkout, use `uv sync --locked --extra semantic` and run the commands via `uv run`. Preparation explicitly fetches 34,725,822 bytes (33.12 MiB) from the pinned public model revision. A clean Linux x86-64 Python 3.11 install added approximately 160 MiB of dependencies on disk, excluding bytecode. CPU and memory costs vary by platform, corpus and token limit. See the [benchmarks](benchmarks/v0.7.0-benchmark.md).

| Environment variable | Default | Meaning |
|---|---:|---|
| `CAREER_SCOUT_SEMANTIC` | Disabled | Set to `1` for local inference. Apply it to the MCP server process to use its semantic tools. |
| `CAREER_SCOUT_SEMANTIC_BATCH` | 16 | Job documents per batch, 1–64 |
| `CAREER_SCOUT_SEMANTIC_TOKENS` | 128 | Tokens per input including query instruction, 32–512. A change requires a new index for the configured input length. |
| `CAREER_SCOUT_SEMANTIC_THREADS` | 2 | CPU inference threads, 1–8 |

Artifacts live under `${XDG_CACHE_HOME:-~/.cache}/career-scout/models/<revision>/`. Supply an absolute XDG cache directory with ordinary directories along that path. Both artifacts are checked for exact size and SHA-256 before use. Preparation can be performed on a connected machine and the two verified files copied to the matching directory on an offline host with the optional packages already installed.

## Model and index

The single backend uses the official quantized **BAAI/bge-small-en-v1.5** model, pinned at revision `c5ac6c397e27c80e0229ec647987f2e553fc0ba9`. CPU ONNX Runtime loads a verified ONNX graph from bytes, and Hugging Face Tokenizers loads its verified JSON. Retrieval applies BGE's search instruction to queries only, with CLS pooling and L2 normalization on both sides. Similar-job search compares document embeddings. Job input uses title and description, with a 4,096-character cap ahead of tokenization. The index uses 384 little-endian float32 components per vector (1,536 bytes) and exact batched dot products.

| File | Bytes | SHA-256 |
|---|---:|---|
| `model_quantized.onnx` | 34,014,426 | `6c9c6101a956d62dfb5e7190c538226c0c5bb9cb27b651234b6df063ee7dbfe4` |
| `tokenizer.json` | 711,396 | `d241a60d5e8f04cc1b2b3e9ef7a4921b27bf526d9f6050ab90f9267a1f9e5c66` |

`semantic build` and `semantic refresh` fill missing or incompatible rows in bounded, committed batches. Retry either after an interruption. A content change invalidates the job's old embedding in the same transaction as the change. If a posting changes during inference, its write is skipped and a later refresh can rebuild it. Coverage refers to open cached postings and the current model and preprocessing configuration. `semantic remove` discards vectors and advances the generation. It preserves the job cache and prepared model.

## Ranking and fallback

`--mode lexical` uses the local FTS5/BM25 path and deterministic query verification. Semantic mode retrieves with cosine similarity. Hybrid unions both sets, deduplicates and uses weighted reciprocal rank fusion (lexical 2.5, dense 1.0, explicit profile evidence 0.25, rank constant 60). When exact matches exist, semantic-only additions are capped at the larger of three or a quarter of the requested limit. Scores explain the candidate source and order. Cosine similarity is an uncalibrated relevance signal.

Use `--location`, `--remote-only`, and `--employment-type` for explicit eligibility constraints. MCP accepts the same structured constraints, plus an optional in-memory `ResumeProfile`. Omitting the query with a usable structured profile searches from bounded title and skill evidence. Explicit `+required`, `-excluded`, quoted terms, and supported seniority intents are checked independently of similarity. Confirmed closures and incompatible postings are excluded. Uncertain candidate eligibility is returned for review. Candidate skill claims, canonical aliases, overlap, unverified requirements, and related suggestions remain separate fields. The result carries no hiring probability, inferred work authorization, or automatically edited candidate profile.

Check `requested_mode`, `used_mode`, `index`, and `fallback` in each response. Missing, disabled, unusable or busy inference can return lexical results. A partial index adds lexical candidates even for a semantic-only request and reports the change to hybrid. A rebuild is useful when vector validation detects invalid cached values. Read-only search and status leave the logical database unchanged.

## Migration and privacy

SQLite v9 adds the vector table, a generation counter, content invalidation, and indexes. The usual SQLite store initialization or an explicit semantic build migrates an existing v8 database transactionally. Back up the database first if you need to return to the previous release. Use SQLite's backup API or `.backup` so committed WAL content is included. A failed migration rolls back its schema changes. An explicit semantic build migrates the schema without importing legacy profile files.

Preparation is the sole networked semantic operation. It retrieves fixed public files through the existing connection-time public-IP validation and verifies their contents before atomic installation. No runtime model fetch, remote inference, model code or pickle deserialization is involved. Model preparation and inference use no candidate files. Only job embeddings are stored. Profile and query embeddings stay in process memory for the request. MCP clients receive the inputs and results they handle through their own transport.

See the [retrieval evaluation](benchmarks/v0.7.0-retrieval-evaluation.md) for the frozen holdout, relevance scores and limitations.
