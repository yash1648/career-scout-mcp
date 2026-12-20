"""Offline semantic invariants and opt-in real model verification."""

from __future__ import annotations

import importlib.util
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest

from career_scout.models import JobPosting, ResumeProfile, now_utc
from career_scout.semantic_backend import (
    DIMENSIONS,
    SemanticConfig,
    SemanticError,
    backend_status,
    get_backend,
)
from career_scout.semantic_index import (
    build_index,
    index_connection,
    index_status,
    remove_index,
)
from career_scout.semantic_search import SearchConstraints, search_index
from career_scout.sqlite_store import SqliteStore

HAS_NUMPY = importlib.util.find_spec("numpy") is not None
numerical = pytest.mark.skipif(not HAS_NUMPY, reason="Run with the semantic extra")


class MockBackend:
    def embed(self, texts, *, query=False):
        return [
            [1.0, 0.0, *([0.0] * (DIMENSIONS - 2))]
            if query or "Python" in text
            else [0.0, 1.0, *([0.0] * (DIMENSIONS - 2))]
            for text in texts
        ]


def posting(key, title, description="Python APIs.", location="India", **kwargs):
    return JobPosting(
        source="synthetic",
        url=f"https://example.org/jobs/{key}",
        title=title,
        description=description,
        locations=[location],
        **kwargs,
    )


@pytest.fixture
def corpus(tmp_path):
    store = SqliteStore(tmp_path / "jobs.db")
    jobs = {
        "a": posting("a", "Python Backend Engineer", employment_types=["full-time"]),
        "b": posting("b", "Backend Developer", "Develop web services with Flask."),
        "c": posting("c", "Python Engineer", location="Canada Only", is_remote=True),
        "d": posting("d", "Python Engineer", location="Remote", is_remote=True),
        "e": posting("e", "Python Engineering Intern", employment_types=["internship"]),
        "f": posting("f", "Senior Python Engineer", "Requires 15+ years."),
        "g": posting("g", "Closed Python Engineer"),
    }
    store.save_jobs(list(jobs.items()), cached_at=now_utc())
    store.record_job_verification("g", status="confirmed_closed", checked_at=now_utc())
    try:
        yield (
            store,
            jobs,
            SemanticConfig(tmp_path / "models", enabled=True, batch_size=2),
        )
    finally:
        store.close()


def test_disabled_fallback_without_model(corpus, monkeypatch):
    store, _, config = corpus

    def unexpected_backend(*args, **kwargs):
        pytest.fail("Disabled search attempted to load a model")

    monkeypatch.setattr("career_scout.semantic_search.get_backend", unexpected_backend)
    result = search_index(store.db_path, replace(config, enabled=False), query="python")
    assert result["used_mode"] == "lexical"
    assert result["fallback"]["code"] == "disabled"
    assert "g" not in [row["job_key"] for row in result["results"]]
    assert all(row["tier"] == "review_required" for row in result["results"])
    assert store.get_job_lifecycle("a")["times_seen"] == 1


def test_model_status_missing_corrupt_and_symlink(tmp_path):
    missing = SemanticConfig(tmp_path / "missing", enabled=True)
    assert backend_status(missing)["model_error"]["code"] == "model_missing"
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "model_quantized.onnx").write_bytes(b"invalid")
    assert (
        backend_status(replace(missing, directory=bad))["model_error"]["code"]
        == "model_corrupt"
    )
    symlink = tmp_path / "link"
    symlink.symlink_to(bad, target_is_directory=True)
    assert (
        backend_status(replace(missing, directory=symlink))["model_error"]["code"]
        == "model_io"
    )
    (bad / "model_quantized.onnx").unlink()
    (bad / "model_quantized.onnx").symlink_to("/dev/null")
    assert (
        backend_status(replace(missing, directory=bad))["model_error"]["code"]
        == "model_io"
    )


def test_missing_runtime_is_structured(tmp_path, monkeypatch):
    monkeypatch.setitem(__import__("sys").modules, "onnxruntime", None)
    with pytest.raises(SemanticError) as error:
        get_backend(SemanticConfig(tmp_path / "model", enabled=True))
    assert error.value.code == "dependency_missing"


def test_v8_migration_and_rollback(corpus, monkeypatch):
    store, _, _ = corpus
    db = store.db_path
    with sqlite3.connect(db) as conn:
        conn.executescript(
            "DROP TRIGGER jobs_embeddings_invalidate;"
            "DROP TABLE job_embeddings; DROP TABLE embedding_generation;"
            "DROP INDEX idx_jobs_analytics; PRAGMA user_version=8;"
        )
    migrate = SqliteStore._migrate_v8_to_v9_locked

    def interrupted(instance):
        migrate(instance)
        raise RuntimeError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(SqliteStore, "_migrate_v8_to_v9_locked", interrupted)
        with pytest.raises(RuntimeError, match="interrupted"):
            SqliteStore(db)
    with sqlite3.connect(db) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 8
        assert not conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='job_embeddings'"
        ).fetchone()
    updated = SqliteStore(db)
    try:
        assert updated.schema_version() == 10
        assert updated.load_job("a")
        assert updated.search_jobs_fts("python")
    finally:
        updated.close()


@numerical
def test_index_partial_resume_invalidate_and_remove(corpus):
    store, jobs, config = corpus
    backend = MockBackend()
    assert (
        build_index(store.db_path, config, max_batches=1, backend=backend)["indexed"]
        == 2
    )
    partial = search_index(
        store.db_path, config, query="python", mode="semantic", backend=backend
    )
    assert partial["used_mode"] == "hybrid"
    assert partial["fallback"]["code"] == "partial_index"
    full = build_index(store.db_path, config, backend=backend)
    assert full["indexed"] == 6 and full["written"] == 4
    assert build_index(store.db_path, config, backend=backend)["written"] == 0

    modified = jobs["a"].model_copy(update={"description": "Write TypeScript."})
    store.save_job("a", modified, cached_at=now_utc())
    with index_connection(store.db_path) as conn:
        assert index_status(conn, config)["indexed"] == 5
        assert index_status(conn, replace(config, input_tokens=64))["indexed"] == 0
    assert build_index(store.db_path, config, backend=backend)["written"] == 1
    assert remove_index(store.db_path) == 6
    assert store.load_job("a") and store.get_job_lifecycle("a")["times_seen"] == 2


@numerical
def test_explicit_constraints_and_stable_tiers(corpus):
    store, _, config = corpus
    backend = MockBackend()
    build_index(store.db_path, config, backend=backend)
    profile = ResumeProfile(skills=["python"], years_experience=3, locations=["India"])
    args = {
        "query": "+Python -closed",
        "constraints": SearchConstraints(employment_type="full-time"),
        "profile": profile,
        "mode": "semantic",
        "backend": backend,
    }
    result = search_index(store.db_path, config, **args)
    assert [r["job_key"] for r in result["results"]] == ["a"]
    assert result["results"][0]["relevance"]["lexical_rank"] is None
    assert result["results"][0]["tier"] == "recommended"
    assert result["results"][0]["skill_evidence"]["candidate_declared"] == ["python"]
    result = search_index(
        store.db_path,
        config,
        query="Python",
        profile=profile,
        mode="hybrid",
        backend=backend,
    )
    keys = [r["job_key"] for r in result["results"]]
    assert not {"c", "f", "g"}.intersection(keys)
    assert "d" in result["review_required"]
    assert keys == [
        r["job_key"]
        for r in search_index(
            store.db_path,
            config,
            query="Python",
            profile=profile,
            mode="hybrid",
            backend=backend,
        )["results"]
    ]
    similar = search_index(
        store.db_path, config, similar_to="https://example.org/jobs/a", backend=backend
    )
    assert "a" not in [r["job_key"] for r in similar["results"]]


@numerical
def test_invalid_vectors_and_inference_failure(corpus):
    store, _, config = corpus

    class BadBackend:
        def embed(self, texts, *, query=False):
            return [[float("nan")] * DIMENSIONS for _ in texts]

    with pytest.raises(SemanticError, match="dimensions or values"):
        build_index(store.db_path, config, backend=BadBackend())
    build_index(store.db_path, config, backend=MockBackend())
    result = search_index(
        store.db_path, config, query="Python", mode="semantic", backend=BadBackend()
    )
    assert (
        result["used_mode"] == "lexical"
        and result["fallback"]["code"] == "invalid_vector"
    )

    class FailingBackend:
        def embed(self, texts, *, query=False):
            raise SemanticError("inference_failed", "Synthetic failure")

    result = search_index(
        store.db_path, config, query="Python", mode="semantic", backend=FailingBackend()
    )
    assert (
        result["used_mode"] == "lexical"
        and result["fallback"]["code"] == "inference_failed"
    )
    with sqlite3.connect(store.db_path) as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE job_embeddings SET vector=x'00'")
        conn.execute(
            "UPDATE job_embeddings SET vector=zeroblob(1536) WHERE job_key='a'"
        )
    result = search_index(
        store.db_path, config, query="Python", mode="semantic", backend=MockBackend()
    )
    assert result["fallback"]["code"] == "invalid_index_vectors"


@numerical
def test_index_removal_and_refresh_during_inference(corpus):
    store, jobs, config = corpus
    started, proceed = Event(), Event()

    class PausingBackend(MockBackend):
        def embed(self, texts, *, query=False):
            started.set()
            assert proceed.wait(10)
            return super().embed(texts, query=query)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            build_index, store.db_path, config, max_batches=1, backend=PausingBackend()
        )
        try:
            assert started.wait(10)
            assert (
                search_index(store.db_path, config, query="Python")["used_mode"]
                == "lexical"
            )
            remove_index(store.db_path)
        finally:
            proceed.set()
        with pytest.raises(SemanticError) as error:
            future.result(timeout=10)
        assert error.value.code == "index_removed"

    started.clear()
    proceed.clear()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            build_index, store.db_path, config, max_batches=1, backend=PausingBackend()
        )
        try:
            assert started.wait(10)
            store.save_job(
                "a",
                jobs["a"].model_copy(
                    update={"description": "Changed during inference."}
                ),
                cached_at=now_utc(),
            )
        finally:
            proceed.set()
        assert future.result(timeout=10)["written"] == 1


def test_index_empty_and_read_only_missing(tmp_path):
    missing = tmp_path / "missing.db"
    config = SemanticConfig(tmp_path / "model", enabled=True)
    with pytest.raises(SemanticError) as error:
        search_index(missing, config, query="Python")
    assert error.value.code == "database_unavailable" and not missing.exists()
    store = SqliteStore(tmp_path / "empty.db")
    try:
        assert build_index(store.db_path, config)["status"] == "empty"
        result = search_index(store.db_path, config, query="Python", mode="semantic")
        assert (
            result["results"] == []
            and result["fallback"]["code"] == "index_unavailable"
        )
    finally:
        store.close()


@pytest.mark.actual_model
def test_pinned_model_inference(corpus, monkeypatch):
    import os

    directory = os.getenv("CAREER_SCOUT_TEST_MODEL_DIR")
    if not directory:
        pytest.skip("Set CAREER_SCOUT_TEST_MODEL_DIR to prepared model artifacts")
    store, _, config = corpus

    def no_network(*args, **kwargs):
        pytest.fail("Offline inference attempted a network connection")

    monkeypatch.setattr("socket.getaddrinfo", no_network)
    config = replace(config, directory=Path(directory))
    assert backend_status(config)["model_available"]
    assert build_index(store.db_path, config)["indexed"] == 6
    result = search_index(
        store.db_path, config, query="Python backend", mode="semantic"
    )
    assert result["used_mode"] == "semantic" and result["results"]


@pytest.mark.asyncio
async def test_mcp_and_cli_enforce_current_eligibility(tmp_path, monkeypatch, capfd):
    """Exercise the registered stdio tools and CLI with the same isolated cache."""
    import json
    import sys

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    from career_scout.cli import main

    model_dir = os.environ.get("CAREER_SCOUT_TEST_MODEL_DIR")
    store = SqliteStore(tmp_path / "eligibility.db")
    open_job = posting(
        "open",
        "Python Software Engineer",
        "Develop Django applications. This role requires 3+ years.",
    )
    closed = posting("closed", "Python Software Engineer", "Build Python APIs.")
    alias = posting("alias", "Python Software Engineer", apply_url=closed.url)
    senior = posting("senior", "Senior Python Software Engineer", "Build Python APIs.")
    store.save_jobs(
        list(
            zip(
                ("open", "closed", "alias", "senior"),
                (open_job, closed, alias, senior),
                strict=True,
            )
        ),
        cached_at=now_utc(),
    )
    store.record_job_verification(
        "closed", status="confirmed_closed", checked_at=now_utc()
    )
    store.close()
    env = {
        "HOME": str(tmp_path),
        "XDG_CACHE_HOME": str(tmp_path),
        "CAREER_SCOUT_DB_PATH": str(store.db_path),
        "CAREER_SCOUT_SEMANTIC": "1" if model_dir else "0",
        "CAREER_SCOUT_DISABLE_BROWSER": "1",
    }
    if model_dir:
        import shutil

        from career_scout.semantic_backend import ARTIFACTS, REVISION

        local = tmp_path / "career-scout" / "models" / REVISION
        local.mkdir(parents=True)
        for name in ARTIFACTS:
            shutil.copyfile(Path(model_dir) / name, local / name)
        cfg = SemanticConfig(local, enabled=True)
        build_index(store.db_path, cfg)

    params = StdioServerParameters(
        command=sys.executable, args=["-m", "career_scout"], env=env
    )
    async with (
        stdio_client(params) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        legacy = await session.call_tool(
            "search_jobs", {"query": "Python", "local_only": True, "compact": False}
        )
        assert {job["url"] for job in legacy.structured_content["jobs"]} == {
            open_job.url,
            senior.url,
        }
        profile = {
            "skills": ["Python"],
            "locations": ["India"],
            "seniority_band": "early_career",
        }
        jobs = [
            job.model_dump(mode="json") for job in (open_job, closed, alias, senior)
        ]
        ranked = await session.call_tool(
            "rank_jobs_tool",
            {
                "profile": {**profile, "years_experience": 0},
                "jobs": jobs,
                "min_score": 0,
            },
        )
        assert ranked.structured_content["ranked"] == []
        ranked_unknown = await session.call_tool(
            "rank_jobs_tool", {"profile": profile, "jobs": jobs, "min_score": 0}
        )
        assert [
            entry["job"]["url"]
            for entry in ranked_unknown.structured_content["review_required"]
        ] == [open_job.url]
        for mode in ("lexical", "semantic", "hybrid"):
            result = await session.call_tool(
                "search_semantic_jobs",
                {
                    "query": "Python",
                    "mode": mode,
                    "profile": {**profile, "years_experience": 0},
                },
            )
            assert result.structured_content["results"] == []
            assert result.structured_content["used_mode"] == (
                mode if model_dir else "lexical"
            )
        similar = await session.call_tool(
            "find_similar_jobs",
            {"job_url": closed.url, "profile": {**profile, "years_experience": 0}},
        )
        assert similar.structured_content["results"] == []
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert main(["semantic", "search", "Python", "--mode", "hybrid"]) == 0
    result = json.loads(capfd.readouterr().out)
    assert {row["job_key"] for row in result["results"]}.isdisjoint({"closed", "alias"})
    assert all(row["tier"] == "review_required" for row in result["results"])
    assert main(["semantic", "similar", closed.url]) == 0
    result = json.loads(capfd.readouterr().out)
    assert {row["job_key"] for row in result["results"]}.isdisjoint({"closed", "alias"})


@pytest.mark.parametrize(
    ("description", "minimum", "maximum"),
    [
        ("This role requires 3+ years.", 3.0, None),
        ("Requirements: at least 3 years.", 3.0, None),
        ("The position requires 3–5 years.", 3.0, 5.0),
        ("The role does not require 3 years of experience.", None, None),
    ],
)
def test_explicit_minimum_phrasing(description, minimum, maximum):
    from career_scout.rank import extract_experience_band

    band = extract_experience_band(posting("phrasing", "Python Engineer", description))
    assert (band.min_years, band.max_years) == (minimum, maximum)
    assert band.strict_minimum is (minimum is not None)
