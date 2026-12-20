# CLI Reference

Entry point: `career-scout-mcp <command> ...` (running with no arguments starts the MCP stdio server).

## Command Groups

### `monitor` — Persistent Monitoring Worker

- `career-scout-mcp monitor run-once` — Run all due saved searches once and exit.
- `career-scout-mcp monitor start [--interval SECONDS] [--concurrency N]` — Run the foreground polling loop (default interval `30.0s`, concurrency `2`). Runs **only** while this process is active.
- `career-scout-mcp monitor status` — Print saved searches and recent monitoring runs.

### `searches` — Saved Search Schedules

- `career-scout-mcp searches list`
- `career-scout-mcp searches add --name NAME --query QUERY [--location LOC] [--profile NAME] [--interval MINUTES] [--min-score FLOAT]` (minimum `--interval`: `15` minutes)
- `career-scout-mcp searches pause NAME`
- `career-scout-mcp searches resume NAME`
- `career-scout-mcp searches delete NAME`

### `notifications` & `digest` — Outbox & Digests

- `career-scout-mcp notifications list [--limit N]`
- `career-scout-mcp notifications deliver [--limit N]` — Optional local `notify-send` delivery for pending outbox items.
- `career-scout-mcp notifications ack EVENT_ID`
- `career-scout-mcp digest build [--period daily|weekly]`
- `career-scout-mcp digest quiet-hours [--start HH:MM] [--end HH:MM] [--timezone TZ] [--disable]`

### `intelligence` — Local Market & Career Analytics

- `career-scout-mcp intelligence market [--role ROLE] [--location LOC] [--country C] [--export PATH] [--format markdown|csv]`
- `career-scout-mcp intelligence career [--role ROLE] [--location LOC] [--country C]`
- `career-scout-mcp intelligence companies [--role ROLE] [--location LOC] [--country C]`
- `career-scout-mcp intelligence snapshots [--period daily|weekly] [--role ROLE] [--location LOC] [--country C]`

### `semantic` — Optional Local ONNX Semantic Search (`[semantic]`)

Requires `CAREER_SCOUT_SEMANTIC=1` and prepared model artifacts (`prepare-model`).

- `career-scout-mcp semantic status`
- `career-scout-mcp semantic prepare-model` (performs explicit download of pinned `BAAI/bge-small-en-v1.5` ONNX + tokenizer verified by SHA-256)
- `career-scout-mcp semantic index [--max-batches N]`
- `career-scout-mcp semantic search QUERY [--mode lexical|semantic|hybrid] [--limit N] [--location LOC] [--remote-only] [--employment-type TYPE]`
- `career-scout-mcp semantic similar JOB_URL [--limit N] [--location LOC] [--remote-only] [--employment-type TYPE]`
- `career-scout-mcp semantic remove-index`

### `resume` & `apply` — Application Intelligence

- `career-scout-mcp resume import PATH [--name NAME] [--activate] [--replace]`
- `career-scout-mcp resume list`
- `career-scout-mcp resume inspect [RESUME_ID]`
- `career-scout-mcp resume select RESUME_ID`
- `career-scout-mcp resume compare RESUME_ID SECOND_RESUME_ID`
- `career-scout-mcp resume confirm EVIDENCE_ID... [--resume-id ID]`
- `career-scout-mcp resume correct EVIDENCE_ID VALUE [--resume-id ID]`
- `career-scout-mcp resume remove RESUME_ID --confirm`
- `career-scout-mcp resume preparations`
- `career-scout-mcp resume remove-preparation PREPARATION_ID --confirm`
- `career-scout-mcp apply analyze|diagnose|tailor|cover-letter|bundle|interview [--job-url URL | --job-text TEXT] [--resume-id ID] [--semantic] [--output DIR] [--overwrite]`
- `career-scout-mcp apply outcomes [--days N]`

### `db` — SQLite Backup & Restore

- `career-scout-mcp db backup DESTINATION` — Creates an integrity-checked SQLite backup (`0o600`, safe during active WAL writes).
- `career-scout-mcp db restore BACKUP_PATH DESTINATION` — Restores a verified backup to a **new** path (refuses to overwrite existing files or symlinks).
