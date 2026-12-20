"""Bounded, resumable SQLite index for public job text."""

from __future__ import annotations

import hashlib
import heapq
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from career_scout.semantic_backend import (
    DIMENSIONS,
    MAX_TEXT,
    EmbeddingBackend,
    SemanticConfig,
    SemanticError,
    get_backend,
)
from career_scout.sqlite_store import SQLITE_SCHEMA_VERSION

_OPEN = "j.closed_at IS NULL AND j.verify_status IS NOT 'confirmed_closed'"
_COMPATIBLE = "e.job_key = j.key AND e.index_id = ?"


@contextmanager
def index_connection(path: Path, *, writable: bool = False):
    mode = "rw" if writable else "ro"
    try:
        conn = sqlite3.connect(
            path.resolve().as_uri() + f"?mode={mode}",
            uri=True,
            timeout=5.0,
        )
        conn.execute("PRAGMA busy_timeout=5000")
    except sqlite3.OperationalError:
        raise SemanticError(
            "database_unavailable", "The local jobs database is unavailable."
        ) from None
    conn.row_factory = sqlite3.Row
    try:
        if (
            writable
            and conn.execute("PRAGMA user_version").fetchone()[0]
            > SQLITE_SCHEMA_VERSION
        ):
            raise SemanticError(
                "unsupported_schema",
                "The database needs a newer version of career-scout-mcp.",
            )
        conn.execute("PRAGMA foreign_keys=ON")
        if not writable:
            conn.execute("BEGIN")
        yield conn
    finally:
        conn.close()


def _has_index(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='job_embeddings'"
        ).fetchone()
        is not None
    )


def index_status(conn: sqlite3.Connection, config: SemanticConfig) -> dict:
    total = conn.execute(f"SELECT count(*) FROM jobs j WHERE {_OPEN}").fetchone()[0]
    if not _has_index(conn):
        return {
            "status": "migration_required",
            "total": total,
            "indexed": 0,
            "index_id": config.index_id,
        }
    indexed = conn.execute(
        f"SELECT count(*) FROM job_embeddings e JOIN jobs j ON {_COMPATIBLE} WHERE {_OPEN}",
        (config.index_id,),
    ).fetchone()[0]
    epoch = conn.execute("SELECT epoch FROM embedding_generation").fetchone()[0]
    return {
        "status": "empty"
        if not total
        else "complete"
        if indexed == total
        else "partial",
        "total": total,
        "indexed": indexed,
        "generation": epoch,
        "index_id": config.index_id,
    }


def remove_index(path: Path) -> int:
    with index_connection(path, writable=True) as conn, conn:
        if not _has_index(conn):
            return 0
        conn.execute("UPDATE embedding_generation SET epoch = epoch + 1 WHERE id = 1")
        return conn.execute("DELETE FROM job_embeddings").rowcount


def _document(row: sqlite3.Row) -> str:
    return f"{row['title'][:512]}\n{row['description'][:MAX_TEXT]}"[:MAX_TEXT]


def normalized_vectors(values, expected: int):
    import numpy as np

    try:
        vectors = np.asarray(values, dtype="<f4")
    except (TypeError, ValueError, OverflowError):
        raise SemanticError("invalid_vector", "Embedding values are invalid.") from None
    if vectors.shape != (expected, DIMENSIONS) or not np.isfinite(vectors).all():
        raise SemanticError(
            "invalid_vector", "Embedding dimensions or values are invalid."
        )
    norms = np.linalg.norm(vectors.astype("float64"), axis=1)
    if (norms <= 0).any():
        raise SemanticError("invalid_vector", "Zero-length embeddings are invalid.")
    return np.asarray(vectors / norms[:, None], dtype="<f4")


def build_index(
    path: Path,
    config: SemanticConfig,
    *,
    max_batches: int = 100,
    backend: EmbeddingBackend | None = None,
) -> dict:
    if not config.enabled:
        raise SemanticError(
            "disabled", "Set CAREER_SCOUT_SEMANTIC=1 to build the local index."
        )
    if not 1 <= max_batches <= 5000:
        raise SemanticError("input_limit", "Index build accepts 1–5,000 batches.")
    written = 0
    with index_connection(path, writable=True) as conn:
        if not _has_index(conn):
            raise SemanticError(
                "migration_required", "Open the database with v0.7 before indexing."
            )
        epoch = conn.execute("SELECT epoch FROM embedding_generation").fetchone()[0]
        cursor = None
        for _ in range(max_batches):
            # Keyset pagination avoids rescanning indexed prefixes inside a build.
            cursor_filter = "AND j.rowid > ?" if cursor is not None else ""
            params = (
                (config.index_id, cursor, config.batch_size)
                if cursor is not None
                else (
                    config.index_id,
                    config.batch_size,
                )
            )
            rows = conn.execute(
                f"""SELECT j.rowid, j.key, j.title, j.description FROM jobs j
                LEFT JOIN job_embeddings e ON {_COMPATIBLE}
                WHERE e.job_key IS NULL AND {_OPEN} {cursor_filter}
                ORDER BY j.rowid LIMIT ?""",
                params,
            ).fetchall()
            if not rows:
                break
            cursor = rows[-1]["rowid"]
            backend = backend or get_backend(config)
            texts = [_document(row) for row in rows]
            vectors = normalized_vectors(backend.embed(texts), len(rows))
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                if (
                    conn.execute("SELECT epoch FROM embedding_generation").fetchone()[0]
                    != epoch
                ):
                    raise SemanticError(
                        "index_removed", "Index removal interrupted the build."
                    )
                for row, text, vector in zip(rows, texts, vectors, strict=True):
                    written += conn.execute(
                        f"""INSERT INTO job_embeddings(job_key, index_id, content_digest, vector)
                        SELECT j.key, ?, ?, ? FROM jobs j
                        WHERE j.key = ? AND j.title = ? AND j.description = ? AND {_OPEN}
                        ON CONFLICT(job_key) DO UPDATE SET
                            index_id=excluded.index_id, content_digest=excluded.content_digest,
                            vector=excluded.vector
                        WHERE job_embeddings.index_id != excluded.index_id
                           OR job_embeddings.content_digest != excluded.content_digest""",
                        (
                            config.index_id,
                            hashlib.sha256(text.encode()).hexdigest(),
                            vector.tobytes(),
                            row["key"],
                            row["title"],
                            row["description"],
                        ),
                    ).rowcount
    with index_connection(path) as snapshot:
        return {**index_status(snapshot, config), "written": written}


def nearest(
    conn: sqlite3.Connection, config: SemanticConfig, vector, *, limit: int
) -> tuple[list[tuple[str, float]], int]:
    """Scan BLOBs in bounded blocks, retaining only the strongest identities."""
    import numpy as np

    rows = conn.execute(
        f"""SELECT e.job_key, e.vector FROM job_embeddings e
        JOIN jobs j ON {_COMPATIBLE} WHERE {_OPEN}""",
        (config.index_id,),
    )
    candidates: list[tuple[float, str]] = []
    invalid = 0
    while batch := rows.fetchmany(512):
        valid = [
            row
            for row in batch
            if isinstance(row["vector"], bytes) and len(row["vector"]) == DIMENSIONS * 4
        ]
        invalid += len(batch) - len(valid)
        if not valid:
            continue
        matrix = np.frombuffer(
            b"".join(row["vector"] for row in valid), dtype="<f4"
        ).reshape(-1, DIMENSIONS)
        norm_ok = np.isclose(
            np.einsum("ij,ij->i", matrix, matrix), 1, atol=1e-4, rtol=0
        )
        invalid += len(valid) - int(norm_ok.sum())
        scores = np.einsum("ij,j->i", matrix, vector)
        candidates = heapq.nsmallest(
            limit,
            (
                *candidates,
                *(
                    (-float(score), row["job_key"])
                    for row, score, ok in zip(valid, scores, norm_ok, strict=True)
                    if ok
                ),
            ),
        )
    return [(key, -score) for score, key in candidates], invalid
