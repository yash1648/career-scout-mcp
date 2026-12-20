"""v0.8.0 candidate privacy, retention and document-security audit."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from career_scout import server
from career_scout.appintel import service
from career_scout.appintel.resume_ingest import (
    ResumeIngestError,
    ingest_resume,
)
from career_scout.models import ResumeProfile
from career_scout.sqlite_store import close_all_stores, get_sqlite_store
from career_scout.store import close_store_connections

RESUME = """\
# Alex Example
Email: alex@example.com | Phone: +1 415 555 0100 | Pune, India

## Skills
Python, FastAPI, PostgreSQL

## Experience
Engineer at Example Labs (Jan 2021 - Present)
"""


@pytest.fixture
def cache_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    yield tmp_path
    close_store_connections()
    close_all_stores()


def _write_resume(tmp_path: Path, name: str = "resume.md", text: str = RESUME) -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_json_contacts_are_redacted_from_values_metadata_and_text(
    tmp_path: Path,
) -> None:
    payload = {
        "basics": {"summary": "Reach me at alex@example.com or +1 415 555 0100"},
        "skills": ["Python"],
        "work": [
            {
                "position": "Dev at alex@example.com",
                "name": "Example",
                "summary": "Call +1 415 555 0100",
            }
        ],
    }
    path = tmp_path / "resume.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    result = ingest_resume(path)
    haystack = json.dumps(result.to_dict(today=None))
    assert "alex@example.com" not in haystack
    assert "415 555" not in haystack
    assert "[redacted-email]" in haystack


def test_mcp_resume_responses_avoid_paths_metadata_and_contacts(
    cache_root: Path, tmp_path: Path
) -> None:
    path = _write_resume(tmp_path)
    imported = asyncio.run(
        server.manage_resume_versions(action="import", path=str(path), activate=True)
    )
    assert imported["success"]
    listed = asyncio.run(server.manage_resume_versions(action="list"))
    for payload in (imported, listed):
        text = json.dumps(payload)
        assert str(tmp_path) not in text
        assert "alex@example.com" not in text
        assert "source_path" not in text
        assert "metadata" not in text
    inspected = asyncio.run(server.manage_resume_versions(action="inspect"))
    inspect_text = json.dumps(inspected)
    assert str(tmp_path) not in inspect_text
    assert "alex@example.com" not in inspect_text
    assert inspected["evidence"]


def test_preparation_history_holds_no_private_claims_and_is_removable(
    cache_root: Path, tmp_path: Path
) -> None:
    path = _write_resume(tmp_path)
    service.import_resume(str(path), activate=True)
    jd = "Backend Engineer\nRequirements:\n- Python required\n- PostgreSQL required"
    out = tmp_path / "bundle"
    service.prepare_documents(job_description=jd, output_dir=str(out))

    history = service.list_preparations()
    assert history["count"] == 1
    record = history["preparations"][0]
    payload_text = json.dumps(record["payload"])
    assert "Engineer at Example Labs" not in payload_text
    assert "alex@example.com" not in payload_text
    assert "Python" not in payload_text
    assert set(record["payload"]) <= {
        "files",
        "zip_path",
        "total_bytes",
        "hard_eligibility",
        "priority",
    }

    document_id = asyncio.run(server.manage_resume_versions(action="list"))[
        "documents"
    ][0]["id"]
    removed = asyncio.run(
        server.manage_resume_versions(
            action="remove", resume_id=document_id, confirm=True
        )
    )
    assert removed["success"]
    kept = service.list_preparations()
    assert kept["count"] == 1
    assert kept["preparations"][0]["document_id"] is None

    with pytest.raises(service.AppIntelError):
        service.remove_preparation(record["id"], confirm=False)
    assert service.remove_preparation(record["id"], confirm=True)["success"]
    assert service.list_preparations()["count"] == 0


def test_resume_versions_and_named_profiles_are_isolated(
    cache_root: Path, tmp_path: Path
) -> None:
    first = _write_resume(tmp_path, "one.md")
    second = _write_resume(
        tmp_path,
        "two.md",
        "## Skills\nGo, Kubernetes\n## Experience\nDev at Y (2018 - 2020)\n",
    )
    service.import_resume(str(first), activate=True)
    service.import_resume(str(second))

    store = get_sqlite_store(cache_root / "career-scout")
    profile = ResumeProfile(skills=["Python"], content_sha256="a" * 64)
    store.save_profile(
        "a" * 64,
        profile,
        cached_at=datetime.now(UTC),
    )
    assert store.delete_profile("a" * 64) is True
    assert store.load_profile("a" * 64) is None
    assert len(store.list_resume_documents()) == 2
    document_id = store.list_resume_documents()[0]["id"]
    assert store.delete_resume_document(document_id) is True
    assert len(store.list_resume_documents()) == 1


def test_appintel_modules_have_no_direct_network_or_process_imports() -> None:
    forbidden = re.compile(
        r"^\s*(?:import|from)\s+(httpx|requests|urllib|socket|aiohttp|subprocess)\b",
        re.MULTILINE,
    )
    for path in Path("src/career_scout/appintel").glob("*.py"):
        assert not forbidden.search(path.read_text(encoding="utf-8")), path


def test_semantic_index_is_job_only(cache_root: Path) -> None:
    store = get_sqlite_store(cache_root / "career-scout")
    columns = {
        row["name"]
        for row in store._conn.execute("PRAGMA table_info(job_embeddings)").fetchall()
    }
    assert columns == {"job_key", "index_id", "content_digest", "vector"}
    tables = {
        row[0]
        for row in store._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    assert not {
        name for name in tables if "resume_embedding" in name or "candidate" in name
    }


def test_errors_do_not_echo_document_content(tmp_path: Path) -> None:
    path = tmp_path / "resume.json"
    path.write_text('{"secret": "alex@example.com"', encoding="utf-8")
    with pytest.raises(ResumeIngestError) as excinfo:
        ingest_resume(path)
    assert excinfo.value.code == "JSON_INVALID"
    assert "alex@example.com" not in excinfo.value.message


def test_bundle_refusal_leaves_no_temporary_files(tmp_path: Path) -> None:
    out = tmp_path / "bundle"
    out.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("keep", encoding="utf-8")
    (out / "a.md").symlink_to(outside)
    from career_scout.appintel.bundle import BundleError, export_bundle

    with pytest.raises(BundleError):
        export_bundle(out, {"a.md": "new"}, overwrite=True)
    assert outside.read_text(encoding="utf-8") == "keep"
    assert not list(out.glob(".bundle-*"))
