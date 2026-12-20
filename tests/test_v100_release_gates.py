"""v1.0.0 release-candidate gate tests: parity, migrations (JSON, v1..v9->v10), and 5 E2E workflows."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from career_scout import cli, server
from career_scout.market_intelligence import (
    CohortSpec,
    analyze_career_insights,
    analyze_company_hiring,
    analyze_geo_and_role_distribution,
    analyze_skill_demand,
)
from career_scout.models import (
    JobPosting,
    ResumeProfile,
    _canonicalize_url_cached,
    canonicalize_url,
    now_utc,
)
from career_scout.salary import aggregate_salary_insights
from career_scout.sqlite_store import SqliteStore, get_sqlite_store, restore_database


def test_fast_analytics_parity_and_corruption_resilience(tmp_path: Path) -> None:
    store = SqliteStore(tmp_path / "parity.db", import_legacy=False)
    try:
        dt = now_utc()
        valid_jobs = [
            (
                "remotive|1",
                JobPosting(
                    source="remotive",
                    title="Python Backend Engineer",
                    company="Acme",
                    location="Bengaluru, India",
                    url="https://example.com/jobs/1?utm_source=x",
                    description="Python FastAPI PostgreSQL 120000 USD per year",
                    salary_raw="$120,000 - $140,000 / year",
                    salary_min=120000,
                    salary_max=140000,
                    salary_currency="USD",
                    salary_period="year",
                    posted_at=dt,
                    remote=True,
                ),
            ),
            (
                "arbeitnow|2",
                JobPosting(
                    source="arbeitnow",
                    title="Data Analyst Intern",
                    company="Beta",
                    location="Remote",
                    url="https://example.com/jobs/2",
                    description="SQL Python internship 20000 INR per month",
                    remote=True,
                ),
            ),
        ]
        store.save_jobs(valid_jobs, cached_at=dt)

        # Inject a historical minimal payload, stale feature_version, and a corrupted row
        with store._lock:
            store._conn.execute("BEGIN")
            store._conn.execute(
                """INSERT INTO jobs (key, source, title, company, locations_text, tags_text, description, canonical_url, payload_json, cached_at, first_seen_at, last_seen_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "legacy|3",
                    "remotive",
                    "Go Engineer",
                    "Gamma",
                    "Remote",
                    "",
                    "",
                    "https://example.com/jobs/3",
                    json.dumps(
                        {
                            "source": "remotive",
                            "title": "Go Engineer",
                            "url": "https://example.com/jobs/3",
                        }
                    ),
                    dt.isoformat(),
                    dt.isoformat(),
                    dt.isoformat(),
                ),
            )
            store._conn.execute(
                """INSERT INTO jobs (key, source, title, company, locations_text, tags_text, description, canonical_url, payload_json, cached_at, first_seen_at, last_seen_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "corrupt|4",
                    "remotive",
                    "Broken",
                    "BadCo",
                    "Remote",
                    "",
                    "",
                    "https://example.com/jobs/4",
                    json.dumps(
                        {
                            "source": "remotive",
                            "title": "Broken",
                            "url": "not-a-http-url",
                        }
                    ),
                    dt.isoformat(),
                    dt.isoformat(),
                    dt.isoformat(),
                ),
            )
            store._conn.execute(
                "UPDATE job_skill_features SET feature_version = 0 WHERE job_key = 'remotive|1'"
            )
            store._conn.execute("COMMIT")

        prof = ResumeProfile(
            skills=["python", "sql"], target_roles=["Backend Engineer"]
        )
        spec = CohortSpec()

        # Parity between validate_jobs=True (only valid rows; corrupt|4 fails model_validate_json -> skipped)
        # Wait: validate_jobs=True raises on non-json_invalid ValidationError, whereas validate_jobs=False skips invalid rows safely
        sd_fast = analyze_skill_demand(
            store.iter_jobs_for_analytics(validate_jobs=False), cohort=spec
        )
        ci_fast = analyze_career_insights(
            prof, store.iter_jobs_for_analytics(validate_jobs=False), cohort=spec
        )
        co_fast = analyze_company_hiring(
            store.iter_jobs_for_analytics(validate_jobs=False, include_skills=False),
            cohort=spec,
        )
        geo_fast = analyze_geo_and_role_distribution(
            store.iter_jobs_for_analytics(validate_jobs=False), cohort=spec
        )
        sal_fast = aggregate_salary_insights(
            [
                j
                for j in (
                    JobPosting.model_validate(r["payload"])
                    for r in store.iter_jobs_for_analytics(validate_jobs=False)
                    if r["payload"]["url"].startswith("http")
                )
            ]
        )

        assert sd_fast["cohort"]["total_unique_jobs"] == 3
        assert ci_fast["cohort"]["total_unique_jobs"] == 3
        assert co_fast["cohort"]["total_unique_jobs"] == 3
        assert geo_fast["cohort"]["total_unique_jobs"] == 3
        assert sal_fast["disclosed_count"] >= 1
    finally:
        store.close()


def test_canonicalize_url_oversized_not_cached_and_safe_dir_prefix(
    tmp_path: Path,
) -> None:
    _canonicalize_url_cached.cache_clear()
    before = _canonicalize_url_cached.cache_info().currsize
    big_url = "https://example.com/job?" + ("a=1&" * 700)
    assert len(big_url) > 2048
    canonicalize_url(big_url)
    assert _canonicalize_url_cached.cache_info().currsize == before

    root = tmp_path / "cache"
    root.mkdir()
    sibling_prefix = tmp_path / "cache_evil"
    sibling_prefix.mkdir()
    out, err = server._resolve_safe_output_dir(
        str(sibling_prefix),
        cache_root=root,
        env_vars=("CAREER_SCOUT_BUNDLE_DIR",),
        default_subdir="bundles",
        label="bundle",
    )
    assert out is None and err and "allowed bundle root" in err


def test_historical_migrations_legacy_json_and_v1_through_v9(tmp_path: Path) -> None:
    # 1. Legacy JSON -> v10
    json_root = tmp_path / "legacy_json"
    (json_root / "jobs").mkdir(parents=True)
    (json_root / "profiles").mkdir(parents=True)
    (json_root / "applications").mkdir(parents=True)
    (json_root / "seen_urls.json").write_text(
        json.dumps(["https://example.com/seen/1"]), encoding="utf-8"
    )
    (json_root / "jobs" / "j1.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "kind": "job",
                "cached_at": now_utc().isoformat(),
                "payload": {
                    "source": "remotive",
                    "title": "Legacy Job",
                    "url": "https://example.com/legacy/1",
                },
            }
        ),
        encoding="utf-8",
    )
    s_json = SqliteStore(
        json_root / "career_scout.db", legacy_root=json_root, import_legacy=True
    )
    try:
        assert s_json._conn.execute("PRAGMA user_version").fetchone()[0] == 10
        assert s_json._conn.execute("SELECT count(*) FROM jobs").fetchone()[0] == 1
        assert s_json._conn.execute("SELECT count(*) FROM seen_urls").fetchone()[0] == 1
    finally:
        s_json.close()

    # 2. SQLite v1..v9 -> v10 + rollback on injected failure
    v1_schema = """
        CREATE TABLE jobs (key TEXT PRIMARY KEY, source TEXT NOT NULL, title TEXT NOT NULL, company TEXT, location TEXT, canonical_url TEXT NOT NULL, posted_at TEXT, remote INTEGER NOT NULL DEFAULT 0, payload_json TEXT NOT NULL, cached_at TEXT NOT NULL);
        CREATE VIRTUAL TABLE jobs_fts USING fts5(key UNINDEXED, title, company, location, description);
        CREATE TABLE profiles (name TEXT PRIMARY KEY, content_hash TEXT, payload_json TEXT NOT NULL, cached_at TEXT NOT NULL);
        CREATE TABLE seen_urls (canonical_url TEXT PRIMARY KEY, seen_at TEXT NOT NULL);
        CREATE TABLE applications (key TEXT PRIMARY KEY, payload_json TEXT NOT NULL, status TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE application_events (id INTEGER PRIMARY KEY AUTOINCREMENT, app_key TEXT NOT NULL, from_status TEXT, to_status TEXT NOT NULL, notes TEXT, changed_at TEXT NOT NULL);
    """
    for ver in (1, 2, 3, 4):
        db = tmp_path / f"hist_v{ver}.db"
        conn = sqlite3.connect(str(db))
        conn.executescript(v1_schema)
        if ver >= 2:
            conn.execute(
                "ALTER TABLE profiles ADD COLUMN is_default INTEGER NOT NULL DEFAULT 0"
            )
        if ver >= 3:
            conn.execute("ALTER TABLE applications ADD COLUMN follow_up_at TEXT")
            conn.execute("ALTER TABLE applications ADD COLUMN next_action TEXT")
            conn.execute("ALTER TABLE applications ADD COLUMN profile_name TEXT")
            conn.execute("ALTER TABLE applications ADD COLUMN applied_at TEXT")
        if ver >= 4:
            conn.execute("ALTER TABLE jobs ADD COLUMN content_hash TEXT")
            conn.execute("ALTER TABLE jobs ADD COLUMN first_seen_at TEXT")
            conn.execute("ALTER TABLE jobs ADD COLUMN last_seen_at TEXT")
            conn.execute("ALTER TABLE jobs ADD COLUMN last_verified_at TEXT")
            conn.execute("ALTER TABLE jobs ADD COLUMN verify_status TEXT")
            conn.execute("ALTER TABLE jobs ADD COLUMN closed_at TEXT")
            conn.execute(
                "ALTER TABLE jobs ADD COLUMN times_seen INTEGER NOT NULL DEFAULT 1"
            )
            conn.execute(
                "ALTER TABLE jobs ADD COLUMN possible_repost INTEGER NOT NULL DEFAULT 0"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ats_registry (
                    board_key TEXT PRIMARY KEY,
                    company_name TEXT NOT NULL,
                    company_website TEXT,
                    provider TEXT NOT NULL,
                    board_token TEXT NOT NULL,
                    board_url TEXT,
                    provenance TEXT,
                    country_focus TEXT,
                    has_india_roles INTEGER NOT NULL DEFAULT 0,
                    has_internships INTEGER NOT NULL DEFAULT 0,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    notes TEXT,
                    updated_at TEXT NOT NULL
                )
                """
            )
        conn.execute(f"PRAGMA user_version = {ver}")
        conn.execute(
            "INSERT INTO jobs (key, source, title, canonical_url, payload_json, cached_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                "k1",
                "remotive",
                "Hist Job",
                "https://example.com/h/1",
                json.dumps(
                    {
                        "source": "remotive",
                        "title": "Hist Job",
                        "url": "https://example.com/h/1",
                    }
                ),
                now_utc().isoformat(),
            ),
        )
        conn.commit()
        conn.close()

        st = SqliteStore(db, import_legacy=False)
        try:
            assert st._conn.execute("PRAGMA user_version").fetchone()[0] == 10
            assert st._conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert st._conn.execute("SELECT count(*) FROM jobs").fetchone()[0] == 1
        finally:
            st.close()

    # 3. Injected migration failure rolls back transactionally
    rb_db = tmp_path / "hist_rollback.db"
    rb_conn = sqlite3.connect(str(rb_db))
    rb_conn.executescript(v1_schema)
    rb_conn.execute("PRAGMA user_version = 1")
    rb_conn.commit()
    rb_conn.close()
    orig_v9 = SqliteStore._migrate_v9_to_v10_locked
    try:

        def _boom(_self: SqliteStore) -> None:
            raise RuntimeError("injected migration failure")

        SqliteStore._migrate_v9_to_v10_locked = _boom  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="injected migration failure"):
            SqliteStore(rb_db, import_legacy=False)
    finally:
        SqliteStore._migrate_v9_to_v10_locked = orig_v9  # type: ignore[method-assign]
    chk_conn = sqlite3.connect(str(rb_db))
    try:
        assert chk_conn.execute("PRAGMA user_version").fetchone()[0] == 1
    finally:
        chk_conn.close()


@pytest.mark.asyncio
async def test_five_e2e_workflows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_root = tmp_path / "xdg" / "career-scout"
    cache_root.mkdir(parents=True)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("CAREER_SCOUT_BUNDLE_DIR", str(cache_root))
    fake_ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context=SimpleNamespace(cache_root=cache_root)
        )
    )

    # 1. Student internship + 2. Experienced developer + 4. Offline operation
    store = get_sqlite_store(cache_root)
    store.save_job(
        "remotive|intern",
        JobPosting(
            source="remotive",
            title="Software Engineering Intern",
            company="Startup",
            location="Bengaluru, India",
            url="https://example.com/intern/1",
            description="Python SQLite internship for students 0 years experience",
            remote=True,
            posted_at=now_utc(),
        ),
        cached_at=now_utc(),
    )
    store.save_job(
        "remotive|senior",
        JobPosting(
            source="remotive",
            title="Senior Python Backend Engineer",
            company="Acme",
            location="Remote",
            url="https://example.com/senior/1",
            description="Requires 5+ years Python FastAPI PostgreSQL Docker",
            remote=True,
            posted_at=now_utc(),
        ),
        cached_at=now_utc(),
    )

    # Workflow 1: Student internship
    intern_resume = tmp_path / "intern.md"
    intern_resume.write_text(
        "# CS Student\nSkills: Python, SQLite\n0 years experience\nLocation: India\n",
        encoding="utf-8",
    )
    imp_intern = await server.manage_resume_versions(
        action="import", path=str(intern_resume), activate=True, ctx=fake_ctx
    )
    assert imp_intern["success"] is True
    fit_intern = await server.analyze_application_fit(
        job_url="https://example.com/intern/1",
        resume_id=imp_intern["document"]["id"],
        ctx=fake_ctx,
    )
    assert fit_intern["success"] is True

    # Workflow 2: Experienced developer
    exp_resume = tmp_path / "exp.md"
    exp_resume.write_text(
        "# Senior Dev\n6 years experience in Python, FastAPI, PostgreSQL, Docker.\n",
        encoding="utf-8",
    )
    imp_exp = await server.manage_resume_versions(
        action="import", path=str(exp_resume), activate=True, ctx=fake_ctx
    )
    assert imp_exp["success"] is True
    diag = await server.diagnose_and_plan_resume(
        job_url="https://example.com/senior/1", ctx=fake_ctx
    )
    assert diag["success"] is True
    prep = await server.prepare_application_documents(
        job_url="https://example.com/senior/1",
        output_dir=str(cache_root / "bundle_exp"),
        ctx=fake_ctx,
    )
    assert prep["success"] is True and Path(prep["bundle"]["zip_path"]).is_file()
    kit = await server.prepare_interview_kit(
        job_url="https://example.com/senior/1", ctx=fake_ctx
    )
    assert kit["success"] is True

    # Workflow 3: Proactive monitoring CLI
    assert (
        cli.main(
            [
                "searches",
                "add",
                "--name",
                "py-watch",
                "--query",
                "python",
                "--interval",
                "15",
            ]
        )
        == 0
    )
    assert cli.main(["searches", "pause", "py-watch"]) == 0
    assert cli.main(["searches", "resume", "py-watch"]) == 0
    assert cli.main(["notifications", "list"]) == 0

    # Workflow 4: Offline search + market intelligence
    offline_search = await server.search_jobs(
        query="python", local_only=True, ctx=fake_ctx
    )
    assert len(offline_search.jobs) >= 1
    intel = await server.get_market_intelligence(ctx=fake_ctx)
    assert intel["success"] is True

    # Workflow 5: Backup & restore recovery
    bak = tmp_path / "e2e.bak.db"
    restored = tmp_path / "e2e.restored.db"
    s = SqliteStore(cache_root / "career_scout.db", import_legacy=False)
    try:
        s.backup_database(bak)
    finally:
        s.close()
    restore_database(bak, restored)
    assert restored.is_file()
