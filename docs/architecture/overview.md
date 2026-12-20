# Architecture Overview

![career-scout-mcp system boundaries](../assets/architecture.svg)

## Execution & Trust Boundaries

1. **MCP Clients & CLI (Untrusted External Prompt Boundary)**
   - `server.py` exposes `33` MCP tools, `3` static resources, `1` resource template, and `4` prompts over stdio.
   - `cli.py` exposes `9` subcommand groups (`monitor`, `searches`, `notifications`, `digest`, `intelligence`, `semantic`, `resume`, `apply`, `db`).
   - Server-side `sanitize_external_text` strips control characters and bounds payload lengths, while external MCP-client prompt injection cannot be fully prevented server-side.

2. **External Job Sources & SSRF Boundary**
   - Public HTTP/RSS adapters and 9 direct ATS providers route through `net_security.py` (`create_ssrf_safe_http_client`), enforcing `trust_env=False`, connection-time IP validation, numeric IP pinning with original TLS SNI/Host preservation, and manual redirect checks (`verify.py`).
   - Optional `[browser]` adapters (`adapters/scrapling.py`) are disabled by default and fail closed when `orjson <= 3.13.0` (`PYSEC-2026-4403..4406`) is installed.

3. **Local-First Core & SQLite v10 (`WAL + FTS5`)**
   - Deduplication (`dedup.py`), boundary-aware skill/intent matching (`skills.py`), and tiered eligibility ranking (`rank.py`: `recommended` / `review_required` / `excluded`) run locally.
   - `sqlite_store.py` persists jobs, lifecycle history, profiles, applications, saved searches, outbox notifications, `market_snapshots`, `job_skill_features`, `job_embeddings`, and `appintel` evidence/preparations with `0o600` file permissions and `backup_database`/`restore_database`.

4. **Explicitly Invoked Monitoring & Optional Semantic Inference**
   - `MonitoringWorker` (`monitor.py`) runs **only** when explicitly started via `career-scout-mcp monitor run-once|start` (never implicitly on MCP startup).
   - Optional CPU ONNX inference (`semantic_backend.py`) runs offline on explicitly prepared `BAAI/bge-small-en-v1.5` artifacts; candidate embeddings are never persisted to `job_embeddings`.

```mermaid
flowchart LR
  Client["MCP Client / CLI"] --> Core["Local Core: Rank, AppIntel, Analytics"]
  Core --> DB["SQLite v10 (WAL + FTS5)"]
  Core -->|SSRF-Pinned HTTP| Portals["Portals & 9 ATS Feeds"]
  Monitor["MonitoringWorker (Explicit CLI)"] --> Core
  Monitor --> Outbox["Notification Outbox"]
  Core -.->|Opt-in Offline| ONNX["BGE-small-en-v1.5 ONNX"]
  DB <-->|Consistent Backup| Bak["db backup / restore"]
```
