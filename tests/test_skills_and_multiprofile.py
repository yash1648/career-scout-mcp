"""Offline tests for skill taxonomy, strict boundary matching, and multi-profile SQLite v2."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from career_scout.models import ResumeProfile
from career_scout.skills import (
    canonicalize_skill,
    categorize_jd_skills,
    extract_experience_range,
    extract_skills_from_text,
    skill_present_in_text,
)
from career_scout.sqlite_store import SQLITE_SCHEMA_VERSION, SqliteStore
from career_scout.store import (
    close_store_connections,
    list_profiles,
    load_latest_profile,
    save_profile,
)


def test_skill_aliases_and_strict_boundary_traps() -> None:
    assert canonicalize_skill("k8s") == "kubernetes"
    assert canonicalize_skill("psql") == "postgresql"
    assert canonicalize_skill("SpringBoot") == "spring boot"
    assert canonicalize_skill("gh actions") == "github actions"
    assert canonicalize_skill("dotnet") == ".net"

    # Short-token false-positive traps
    assert skill_present_in_text("We use JavaScript and TypeScript.", "java") is False
    assert skill_present_in_text("Deploy on Google Cloud with Django.", "go") is False
    assert skill_present_in_text("Styled with CSS and C++.", "c") is False
    assert skill_present_in_text("Built with React and Rust.", "r") is False
    assert skill_present_in_text("Uses PostgreSQL and MySQL.", "sql") is False

    # Punctuated skills still match accurately
    extracted = extract_skills_from_text("Stack: C++, C#, .NET, k8s, psql, py")
    assert {"c++", "c#", ".net", "kubernetes", "postgresql", "python"} <= set(extracted)


def test_experience_extraction_and_jd_categorization() -> None:
    assert extract_experience_range("Experience: 0-2 years in backend") == (0.0, 2.0)
    assert extract_experience_range("Looking for 3+ years of Python") == (3.0, None)
    assert extract_experience_range("Open to fresher and new grad") == (0.0, 1.0)
    assert extract_experience_range("No experience mentioned") == (None, None)

    jd = """
    Required: Python, FastAPI, PostgreSQL
    Nice to have: Kubernetes, Terraform
    """
    req, pref = categorize_jd_skills(jd)
    assert set(req) >= {"python", "fastapi", "postgresql"}
    assert set(pref) >= {"kubernetes", "terraform"}
    assert "python" not in pref


def test_multiprofile_persistence_and_v1_migration(tmp_path: Path) -> None:
    # Build a v1 SQLite database fixture manually
    db_path = tmp_path / "career_scout.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE jobs (
            key TEXT PRIMARY KEY, source TEXT NOT NULL, canonical_url TEXT NOT NULL,
            title TEXT NOT NULL, company TEXT NOT NULL, locations_text TEXT NOT NULL,
            tags_text TEXT NOT NULL, description TEXT NOT NULL, posted_at TEXT,
            cached_at TEXT NOT NULL, payload_json TEXT NOT NULL
        );
        CREATE TABLE profiles (
            key TEXT PRIMARY KEY, cached_at TEXT NOT NULL, payload_json TEXT NOT NULL
        );
        CREATE TABLE applications (
            key TEXT PRIMARY KEY, canonical_url TEXT NOT NULL, source TEXT NOT NULL,
            status TEXT NOT NULL, notes TEXT NOT NULL, title TEXT NOT NULL,
            company TEXT NOT NULL, updated_at TEXT NOT NULL, cached_at TEXT NOT NULL,
            payload_json TEXT NOT NULL
        );
        CREATE TABLE application_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            application_key TEXT NOT NULL REFERENCES applications(key) ON DELETE CASCADE,
            canonical_url TEXT NOT NULL, status TEXT NOT NULL, notes TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE seen_urls (canonical_url TEXT PRIMARY KEY, first_seen_at TEXT NOT NULL);
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        PRAGMA user_version = 1;
        """
    )
    p1 = ResumeProfile(
        skills=["Java", "Spring Boot"],
        core_skills=["Java"],
        years_experience=2.0,
        content_sha256="1" * 64,
    )
    conn.execute(
        "INSERT INTO profiles(key, cached_at, payload_json) VALUES (?, ?, ?)",
        ("1" * 64, "2026-01-01T00:00:00+00:00", json.dumps(p1.model_dump(mode="json"))),
    )
    conn.execute(
        "INSERT INTO meta(key, value) VALUES ('legacy_json_migrated_at', '2026-01-01T00:00:00+00:00')"
    )
    conn.commit()
    conn.close()

    # Open via SqliteStore -> migrates v1 -> v2 without losing p1
    s = SqliteStore(db_path, legacy_root=tmp_path)
    assert s.schema_version() == SQLITE_SCHEMA_VERSION
    s.close()

    try:
        p2 = ResumeProfile(
            skills=["Python", "FastAPI"],
            core_skills=["Python"],
            years_experience=4.0,
            content_sha256="2" * 64,
        )
        save_profile(p2, root=tmp_path, profile_name="backend", set_default=True)

        assert load_latest_profile(root=tmp_path).value == p2
        assert load_latest_profile(root=tmp_path, profile_name="default").value == p1
        assert load_latest_profile(root=tmp_path, profile_name="backend").value == p2

        summaries = list_profiles(root=tmp_path)
        assert len(summaries) == 2
        assert any(
            item["name"] == "backend" and item["is_default"] for item in summaries
        )
    finally:
        close_store_connections()
