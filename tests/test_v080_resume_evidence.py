"""v0.8.0 resume ingestion, evidence provenance, bounds and privacy."""

from __future__ import annotations

import json
import zipfile
from datetime import date
from pathlib import Path

import pytest

from career_scout.appintel.models import (
    EmploymentPeriod,
    PartialDate,
    merge_employment_periods,
)
from career_scout.appintel.resume_ingest import (
    MAX_FILE_BYTES,
    ResumeIngestError,
    extract_resume_text,
    ingest_resume,
)

RESUME = """\
# Alex Example
Email: alex@example.com | Phone: +1 415 555 0100 | Pune, India
Authorized to work in India

## Skills
Python, FastAPI, PostgreSQL, Docker, AWS

## Experience
Senior Backend Engineer at Example Labs (Jan 2021 - Present)
- Built FastAPI services on AWS reducing latency by 30%.
Backend Engineer at Sample Co (2020 - 2020)
- Delivered PostgreSQL APIs with Docker.

## Education
B.Tech Computer Science, Example University (2019)

## Projects
Built a job search API with FastAPI and PostgreSQL serving 10k requests.

## Certifications
AWS Certified Developer
"""


def test_text_extraction_keeps_provenance_and_status() -> None:
    result = extract_resume_text(RESUME, fmt="md")
    assert "Skills" in result.skills() or "Python" in result.skills()
    for ev in result.evidence:
        assert ev.evidence_id.startswith("ev-")
        assert ev.status in {"explicit", "inferred", "ambiguous", "unknown"}
        if ev.status == "explicit":
            assert ev.source.section
    assert len(result.employments) == 2
    assert any(ev.kind == "metric" for ev in result.evidence)
    assert "experience" in result.sections


def test_contact_details_are_flagged_but_never_stored() -> None:
    result = extract_resume_text(RESUME, fmt="md")
    assert result.contact_flags["email"] is True
    assert result.contact_flags["phone"] is True
    assert "alex@example.com" not in result.text
    assert "415 555" not in result.text
    assert "[redacted-email]" in result.text
    assert "[redacted-phone]" in result.text


def test_date_ranges_are_not_mistaken_for_phone_numbers() -> None:
    result = extract_resume_text(RESUME, fmt="md")
    assert len(result.employments) == 2
    assert "2020 - 2020" in result.text


def test_overlapping_employment_is_not_double_counted() -> None:
    periods = [
        EmploymentPeriod(
            title="Engineer",
            employer="A",
            start=PartialDate(2020, 1),
            end=PartialDate(2021, 12),
        ),
        EmploymentPeriod(
            title="Consultant",
            employer="B",
            start=PartialDate(2021, 6),
            end=PartialDate(2021, 12),
        ),
    ]
    totals = merge_employment_periods(periods, today=date(2026, 1, 1))
    assert totals.estimate_months == 24
    assert totals.overlaps_merged == 1
    assert totals.estimate_years == 2.0


def test_partial_dates_expose_a_range_instead_of_inventing_months() -> None:
    period = EmploymentPeriod(
        title="Engineer", employer="A", start=PartialDate(2020), end=PartialDate(2021)
    )
    low, estimate, high = period.month_range(date(2026, 1, 1))
    assert low < high
    assert high == 24
    assert low <= 12
    assert 1 <= estimate <= 24


def test_unreadable_section_is_unknown_not_empty() -> None:
    result = extract_resume_text("## Skills\n\n## Experience\n", fmt="md")
    unknown = [ev for ev in result.evidence if ev.kind == "unknown"]
    assert unknown
    assert any("section_unreadable" in warning for warning in result.warnings)


def test_json_file_import(tmp_path: Path) -> None:
    path = tmp_path / "resume.json"
    path.write_text(
        json.dumps({"skills": ["Python", "FastAPI"], "work": [{"position": "Dev"}]}),
        encoding="utf-8",
    )
    result = ingest_resume(path)
    assert result.format == "json"
    assert any(ev.kind == "skill" for ev in result.evidence)
    assert any(ev.kind == "experience" for ev in result.evidence)


def test_missing_unsupported_and_oversized_inputs(tmp_path: Path) -> None:
    with pytest.raises(ResumeIngestError) as missing:
        ingest_resume(tmp_path / "nope.md")
    assert missing.value.code == "FILE_NOT_FOUND"

    bad = tmp_path / "resume.xyz"
    bad.write_text("x", encoding="utf-8")
    with pytest.raises(ResumeIngestError) as unsupported:
        ingest_resume(bad)
    assert unsupported.value.code == "UNSUPPORTED_TYPE"

    big = tmp_path / "resume.txt"
    big.write_bytes(b"x" * (MAX_FILE_BYTES + 1))
    with pytest.raises(ResumeIngestError) as oversized:
        ingest_resume(big)
    assert oversized.value.code == "FILE_TOO_LARGE"


def test_docx_decompression_bomb_is_refused(tmp_path: Path) -> None:
    bomb = tmp_path / "resume.docx"
    with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", b"0" * (2 * 1024 * 1024))
    with pytest.raises(ResumeIngestError) as excinfo:
        ingest_resume(bomb)
    assert excinfo.value.code == "DECOMPRESSION_BOMB"


def test_scanned_pdf_warns_without_ocr(tmp_path: Path, monkeypatch) -> None:
    pdf = tmp_path / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4\n/Type /Page\n%%EOF\n")

    def fake_convert(*args, **kwargs):
        return " \n \n "

    monkeypatch.setattr("career_scout.resume.convert_document", fake_convert)
    result = ingest_resume(pdf)
    assert "scanned_pdf_suspected_no_ocr" in result.warnings
    assert "no_recognised_sections" in result.warnings


def test_text_is_truncated_at_the_limit() -> None:
    huge = "## Skills\n" + ("Python " * 60_000)
    result = extract_resume_text(huge, fmt="md")
    assert result.truncated is True
    assert "text_truncated" in result.warnings
    assert result.text_chars <= 200_000
