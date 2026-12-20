"""Batch 5 regression tests for Workable, SmartRecruiters, Recruitee, Personio XML, and optional Adzuna."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from career_scout.adapters.ats_boards import (
    ATSBoardConfig,
    ATSBoardsAdapter,
    PortalFetchError,
    build_board_url,
    parse_personio_jobs,
    parse_recruitee_jobs,
    parse_smartrecruiters_jobs,
    parse_workable_jobs,
)


def test_build_board_url_for_all_seven_providers() -> None:
    assert (
        build_board_url("workable", "huggingface")
        == "https://apply.workable.com/api/v1/widget/accounts/huggingface"
    )
    assert (
        build_board_url("smartrecruiters", "Visa")
        == "https://api.smartrecruiters.com/v1/companies/Visa/postings?limit=100&offset=0"
    )
    assert (
        build_board_url("recruitee", "bunq") == "https://bunq.recruitee.com/api/offers"
    )
    assert (
        build_board_url("personio", "personio")
        == "https://personio.jobs.personio.com/xml"
    )


def test_parse_workable_jobs() -> None:
    payload = {
        "name": "Hugging Face",
        "jobs": [
            {
                "title": "ML Systems Engineer",
                "shortcode": "ABC123",
                "employment_type": "Full-time",
                "telecommuting": True,
                "url": "https://apply.workable.com/huggingface/j/ABC123/",
                "application_url": "https://apply.workable.com/huggingface/j/ABC123/apply/",
                "published_on": "2026-12-10",
                "city": "Paris",
                "country": "France",
            }
        ],
    }
    jobs = parse_workable_jobs(payload, ATSBoardConfig("workable", "huggingface"))
    assert len(jobs) == 1
    j = jobs[0]
    assert j.source == "workable:huggingface"
    assert j.company == "Hugging Face"
    assert j.is_remote is True
    assert j.apply_url == "https://apply.workable.com/huggingface/j/ABC123/apply/"
    assert j.posted_at is not None


def test_parse_smartrecruiters_jobs() -> None:
    payload = {
        "totalFound": 1,
        "content": [
            {
                "id": "7440001",
                "name": "Backend Java Engineer",
                "company": {"name": "Visa"},
                "location": {"city": "Bengaluru", "country": "in", "remote": False},
                "releasedDate": "2026-12-15T10:00:00.000Z",
                "typeOfEmployment": {"label": "Full-time"},
            }
        ],
    }
    jobs = parse_smartrecruiters_jobs(
        payload, ATSBoardConfig("smartrecruiters", "Visa")
    )
    assert len(jobs) == 1
    j = jobs[0]
    assert j.source == "smartrecruiters:Visa"
    assert j.company == "Visa"
    assert "Bengaluru" in j.locations[0]
    assert j.posted_at is not None


def test_parse_recruitee_jobs() -> None:
    payload = {
        "offers": [
            {
                "id": 42,
                "title": "Python Backend Developer",
                "company_name": "Bunq",
                "careers_url": "https://bunq.recruitee.com/o/python-backend",
                "careers_apply_url": "https://bunq.recruitee.com/o/python-backend/c/new",
                "location": "Amsterdam, Netherlands",
                "remote": False,
                "hybrid": True,
                "created_at": "2026-12-14T09:00:00Z",
                "description": "<p>Python and FastAPI</p>",
            }
        ]
    }
    jobs = parse_recruitee_jobs(payload, ATSBoardConfig("recruitee", "bunq"))
    assert len(jobs) == 1
    j = jobs[0]
    assert j.source == "recruitee:bunq"
    assert j.apply_url == "https://bunq.recruitee.com/o/python-backend/c/new"
    assert j.description == "Python and FastAPI"


def test_parse_personio_xml_and_reject_xxe_doctype() -> None:
    xml_ok = b"""<?xml version="1.0" encoding="UTF-8"?>
    <workzag-jobs>
      <position>
        <id>101</id>
        <subcompany>Personio SE</subcompany>
        <office>Munich</office>
        <name>Platform Engineer</name>
        <jobDescriptions>
          <jobDescription><name>Role</name><value>&lt;p&gt;Kubernetes and Go&lt;/p&gt;</value></jobDescription>
        </jobDescriptions>
        <employmentType>permanent</employmentType>
        <createdAt>2026-12-12T08:00:00+00:00</createdAt>
        <applyUrl>https://personio.jobs.personio.com/job/101?apply=true</applyUrl>
      </position>
    </workzag-jobs>"""
    jobs = parse_personio_jobs(xml_ok, ATSBoardConfig("personio", "personio"))
    assert len(jobs) == 1
    assert jobs[0].source == "personio:personio"
    assert jobs[0].url == "https://personio.jobs.personio.com/job/101"
    assert jobs[0].apply_url == "https://personio.jobs.personio.com/job/101?apply=true"
    assert "Kubernetes" in (jobs[0].description or "")

    xxe_payload = b"""<?xml version="1.0"?>
    <!DOCTYPE foo [ <!ENTITY xxe SYSTEM "file:///etc/passwd"> ]>
    <workzag-jobs><position><id>1</id><name>&xxe;</name></position></workzag-jobs>"""
    with pytest.raises(PortalFetchError):
        parse_personio_jobs(xxe_payload, ATSBoardConfig("personio", "personio"))
    utf16_doctype = '<!DOCTYPE workzag-jobs><workzag-jobs/>'.encode("utf-16")
    with pytest.raises(PortalFetchError, match="DOCTYPE"):
        parse_personio_jobs(utf16_doctype, ATSBoardConfig("personio", "personio"))


@pytest.mark.asyncio
async def test_ats_boards_adapter_fetches_personio_xml_safely(tmp_path: Path) -> None:
    cfg = tmp_path / "boards.json"
    cfg.write_text(
        json.dumps({"boards": [{"provider": "personio", "token": "personio"}]}),
        encoding="utf-8",
    )
    xml_ok = """<?xml version="1.0" encoding="UTF-8"?>
    <workzag-jobs><position><id>101</id><name>Python Engineer</name><office>Remote</office><createdAt>2026-12-12T08:00:00Z</createdAt></position></workzag-jobs>"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, text=xml_ok, headers={"content-type": "application/xml"}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = ATSBoardsAdapter(client=client, config_path=cfg)
        jobs = await adapter.fetch("Python")
    assert len(jobs) == 1
    assert jobs[0].title == "Python Engineer"


@pytest.mark.asyncio
async def test_adzuna_adapter_disabled_without_creds_and_parses_when_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from career_scout.adapters.adzuna import AdzunaAdapter

    monkeypatch.delenv("CAREER_SCOUT_ADZUNA_APP_ID", raising=False)
    monkeypatch.delenv("CAREER_SCOUT_ADZUNA_APP_KEY", raising=False)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(500))
    ) as client:
        disabled = AdzunaAdapter(client=client)
        assert not AdzunaAdapter.is_configured()
        h = await disabled.health()
        assert h.status == "unavailable"
        assert await disabled.fetch("python") == []

    monkeypatch.setenv("CAREER_SCOUT_ADZUNA_APP_ID", "demo-id")
    monkeypatch.setenv("CAREER_SCOUT_ADZUNA_APP_KEY", "demo-key")
    assert AdzunaAdapter.is_configured()
    payload = {
        "results": [
            {
                "id": "999",
                "title": "Python Backend Developer",
                "company": {"display_name": "Acme India"},
                "location": {"display_name": "Bengaluru, Karnataka"},
                "redirect_url": "https://www.adzuna.in/details/999",
                "created": "2026-12-17T12:00:00Z",
                "description": "FastAPI and PostgreSQL",
                "salary_min": 1200000,
                "salary_max": 1800000,
            }
        ]
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=payload))
    ) as client:
        enabled = AdzunaAdapter(client=client)
        jobs = await enabled.fetch("python", {"country": "in"})
    assert len(jobs) == 1
    assert jobs[0].source == "adzuna"
    assert jobs[0].salary_currency == "INR"
    assert jobs[0].salary_min == 1200000.0
