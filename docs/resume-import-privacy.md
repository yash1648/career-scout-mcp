# Resume import, retention and privacy

This page describes exactly what application intelligence stores when a resume
is imported, how to remove it, and what deletion cannot guarantee.

## What is stored

Stored in the local SQLite database (`career_scout.db`, schema v10):

- the extracted resume text, bounded to 200,000 characters, with email
  addresses and phone-like numbers replaced by `[redacted-email]` and
  `[redacted-phone]`;
- a SHA-256 content digest of the imported file for duplicate detection and
  provenance, and a digest of the stored text;
- structured evidence rows: kind, value, status, source section and line range,
  a short excerpt, and metadata;
- employment periods with explicit date precision and derived duration ranges;
- document metadata such as section names, contact-presence flags (booleans
  only) and warnings;
- application-preparation records when a bundle is exported.

## What is not stored

- The original PDF, DOCX, Markdown or JSON file bytes. The selected file stays
  where it is on disk; only extracted text is copied.
- Email addresses or phone numbers as values. Only booleans saying whether they
  were detected are kept.
- Candidate embeddings. The semantic job index is job-only and is never used for
  candidate data.
- Anything sent to a remote service. The server makes no network request during
  these operations.

## Location and permissions

The database lives under the cache root (`$XDG_CACHE_HOME/career-scout` by
default, or `CAREER_SCOUT_DB_PATH`). Its directory is `0700`; the database,
`-wal` and `-shm` files are `0600`.

## Duplicate detection

The imported file's SHA-256 digest identifies a version. Importing identical
content again returns the existing version and does **not** overwrite it.
Re-importing requires an explicit `replace=true` (MCP) or `--replace` (CLI),
which deletes the previous version first.

The original filesystem path is not retained in new imports and is not returned
by MCP responses. Structured JSON resume values, excerpts and string metadata
are passed through the same contact redaction as plain text.

## Preparation history

Bundle exports record a manifest only: file names, total bytes, hard eligibility
and priority. No resume excerpt, claim or contact detail is copied into it. The
history is independently removable with `resume remove-preparation <id> --yes`
(or the `remove-preparation` MCP action) and is never tied to application status
history.

## Deleting a version

`remove_resume` / `resume remove <id> --yes` deletes the document row. Its
evidence rows are removed by `ON DELETE CASCADE`. Application-preparation
history is kept, with its `document_id` set to null; unrelated application
history is never deleted.

## What deletion cannot guarantee

- **SQLite backups** and copies made by other tools may still contain the data.
- **WAL and SHM files** can retain deleted pages until a checkpoint and
  `VACUUM`; they are not shrunk automatically.
- **Filesystem journals, snapshots and SSDs** may keep old blocks after the file
  is overwritten. Secure erasure cannot be guaranteed on flash storage.

For a stronger local cleanup, stop the server, remove the database's backup
copies, then run `VACUUM` on the database. Even that does not erase SSD
remnants.

## Migration and backup

The v9-to-v10 migration is additive and transactional. Existing jobs,
profiles and applications are untouched. Before upgrading, copy the database
while the server is stopped:

```bash
cp --preserve=mode ~/.cache/career-scout/career_scout.db /secure/backup/career_scout-v9.db
```

A failed migration rolls back to schema v9. To restore, stop the server and
copy the backup back. Do not delete `-wal`/`-shm` files while the server is
running.

## Client-side privacy boundary

The MCP server processes everything locally. An MCP client, however, may send
tool results to its own remote model or service. Once resume content leaves the
server toward a cloud-hosted client, this project cannot control or guarantee
that processing. "Local-first" describes the server, not every client that
connects to it.

## Safety bounds

- file size: 10 MiB;
- PDF pages: 200;
- archive entries: 5,000; decompressed size: 100 MiB; compression ratio: 200;
- extracted text: 200,000 characters; lines: 20,000;
- JSON depth: 20; JSON items: 50,000.

Macros, embedded scripts, links and external references are never executed.
PDF/DOCX parsing is optional and requires the existing markitdown bridge.
