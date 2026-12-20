"""v0.8.0 documents, bundles, interview prep, outcomes and semantic fallback."""

from __future__ import annotations

import stat
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from career_scout.appintel.bundle import (
    BundleError,
    csv_safe,
    export_bundle,
    safe_filename,
)
from career_scout.appintel.cover_letter import build_cover_letter
from career_scout.appintel.interview import build_interview_kit
from career_scout.appintel.matching import match_requirements
from career_scout.appintel.outcomes import analyze_outcomes
from career_scout.appintel.requirements import extract_requirements
from career_scout.appintel.resume_ingest import extract_resume_text
from career_scout.appintel.semantic import semantic_hints
from career_scout.appintel.tailoring import build_tailoring_plan
from career_scout.store import ApplicationEntry, ApplicationStatus

TODAY = datetime(2026, 12, 20, tzinfo=UTC)
RESUME_TEXT = """\
# Alex Example
Pune, India

## Skills
Python, FastAPI, PostgreSQL, Docker

## Experience
Senior Backend Engineer at Example Labs (Jan 2021 - Present)
- Built FastAPI services on PostgreSQL reducing latency by 30%.

## Education
B.Tech Computer Science, Example University (2019)

## Projects
Job API built with FastAPI and PostgreSQL serving 10k requests.
"""
JD = """\
Senior Backend Engineer
Requirements:
- 3+ years of experience with Python
- Must know FastAPI or Django
- PostgreSQL required
- Kubernetes required
Preferred:
- AWS experience
"""


def _analysis():
    resume = extract_resume_text(RESUME_TEXT, fmt="md")
    reqs = extract_requirements(JD)
    report = match_requirements(reqs, resume, today=TODAY.date())
    return resume, reqs, report


def test_tailoring_statements_are_traceable_and_change_no_facts() -> None:
    resume, _reqs, report = _analysis()
    plan = build_tailoring_plan(
        resume, report, target_title="Backend", target_company="X"
    )
    known = {ev.evidence_id for ev in resume.evidence}
    for statement in plan.suggested_descriptions:
        assert statement.evidence_ids
        assert set(statement.evidence_ids) <= known
    assert plan.comparison["facts_changed"] == 0
    assert any("never modified" in note for note in plan.notes)


def test_cover_letter_uses_placeholders_and_cites_evidence() -> None:
    resume, _reqs, report = _analysis()
    letter = build_cover_letter(resume, report, target_title="", target_company="")
    assert "[job title]" in letter.placeholders
    assert "[company]" in letter.placeholders
    assert "[your motivation for this role]" in letter.placeholders
    assert "[your name]" in letter.placeholders
    assert letter.unverified is True
    lower = letter.body.lower()
    for fabrication in (
        "excited to join",
        "referred by",
        "spoke with",
        "dream company",
    ):
        assert fabrication not in lower
    context = letter.writing_context
    assert context["untrusted_inputs"] == ["job description", "resume content"]
    assert any("Do not invent" in item for item in context["instructions"])


def test_interview_kit_is_labelled_as_practice() -> None:
    resume, _reqs, report = _analysis()
    kit = build_interview_kit(resume, report)
    assert kit.practice_questions
    assert all(q["company_specific"] is False for q in kit.practice_questions)
    assert "not actual company interview questions" in kit.disclaimer
    assert kit.star_template["Result"].startswith("The measured outcome")


def test_bundle_rejects_traversal_and_injection() -> None:
    with pytest.raises(BundleError) as excinfo:
        safe_filename("../evil.md")
    assert excinfo.value.code == "UNSAFE_FILENAME"
    with pytest.raises(BundleError):
        safe_filename("/etc/passwd")
    assert csv_safe("=cmd|' /C calc'!A0").startswith("'")
    assert csv_safe("normal text") == "normal text"


def test_bundle_writes_private_atomic_files_and_respects_overwrite(
    tmp_path: Path,
) -> None:
    out = tmp_path / "bundle"
    result = export_bundle(out, {"a.md": "hello", "b.csv": "x,y\n1,2\n"})
    assert sorted(result.files) == ["a.md", "b.csv"]
    assert stat.S_IMODE((out / "a.md").stat().st_mode) == 0o600
    assert stat.S_IMODE(out.stat().st_mode) == 0o700
    with zipfile.ZipFile(result.zip_path) as archive:
        assert sorted(archive.namelist()) == ["a.md", "b.csv"]
    with pytest.raises(BundleError) as exists:
        export_bundle(out, {"a.md": "changed"})
    assert exists.value.code == "EXISTS"
    export_bundle(out, {"a.md": "changed"}, overwrite=True)
    assert (out / "a.md").read_text(encoding="utf-8") == "changed"


def test_bundle_refuses_symlink_targets(tmp_path: Path) -> None:
    out = tmp_path / "bundle"
    out.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("secret", encoding="utf-8")
    (out / "a.md").symlink_to(outside)
    with pytest.raises(BundleError) as excinfo:
        export_bundle(out, {"a.md": "new"}, overwrite=True)
    assert excinfo.value.code == "SYMLINK_REFUSED"
    assert outside.read_text(encoding="utf-8") == "secret"


def _entry(
    url: str, status: ApplicationStatus, applied: datetime, **kwargs
) -> ApplicationEntry:
    return ApplicationEntry(
        canonical_url=url,
        source="remotive",
        status=status,
        title=kwargs.get("title", "Backend Engineer"),
        company=kwargs.get("company", "Example"),
        applied_at=applied,
        profile_name=kwargs.get("profile_name"),
    )


def test_outcome_denominators_pending_and_small_samples() -> None:
    base = TODAY - timedelta(days=40)
    applications = [
        _entry("https://j/1", ApplicationStatus.REJECTED, base),
        _entry("https://j/2", ApplicationStatus.INTERVIEW, base + timedelta(days=1)),
        _entry("https://j/3", ApplicationStatus.OFFER, base + timedelta(days=2)),
        _entry("https://j/4", ApplicationStatus.APPLIED, base + timedelta(days=3)),
    ]
    events = [
        {
            "canonical_url": "https://j/1",
            "status": "applied",
            "created_at": base.isoformat(),
        },
        {
            "canonical_url": "https://j/1",
            "status": "rejected",
            "created_at": (base + timedelta(days=10)).isoformat(),
        },
        {
            "canonical_url": "https://j/2",
            "status": "applied",
            "created_at": (base + timedelta(days=1)).isoformat(),
        },
        {
            "canonical_url": "https://j/2",
            "status": "interview",
            "created_at": (base + timedelta(days=6)).isoformat(),
        },
        {
            "canonical_url": "https://j/3",
            "status": "applied",
            "created_at": (base + timedelta(days=2)).isoformat(),
        },
        {
            "canonical_url": "https://j/3",
            "status": "interview",
            "created_at": (base + timedelta(days=5)).isoformat(),
        },
        {
            "canonical_url": "https://j/3",
            "status": "offer",
            "created_at": (base + timedelta(days=12)).isoformat(),
        },
        {
            "canonical_url": "https://j/4",
            "status": "applied",
            "created_at": (base + timedelta(days=3)).isoformat(),
        },
    ]
    result = analyze_outcomes(applications, events, now=TODAY)
    assert result.totals["applied"] == 4
    assert result.totals["responded"] == 3
    assert result.totals["interviewed"] == 2
    assert result.totals["offered"] == 1
    assert result.totals["rejected"] == 1
    # An in-progress interview is pending, not a rejection.
    assert result.totals["pending"] == 2
    assert result.response_rate.value == 0.75
    assert result.interview_conversion.value == 0.5
    assert result.offer_conversion_from_interviews.value == 0.5
    assert result.time_to_first_response.to_dict()["median"] == 5.0
    assert result.response_rate.small_sample is True
    assert any("pending" in warning for warning in result.sample_warnings)
    assert any("not establish causation" in item for item in result.limitations)


def test_outcome_window_excludes_old_applications() -> None:
    old = TODAY - timedelta(days=400)
    applications = [_entry("https://old", ApplicationStatus.REJECTED, old)]
    events = [
        {
            "canonical_url": "https://old",
            "status": "applied",
            "created_at": old.isoformat(),
        }
    ]
    result = analyze_outcomes(applications, events, now=TODAY, period_days=90)
    assert result.totals["tracked"] == 0


def test_semantic_hints_fall_back_without_a_model(tmp_path: Path) -> None:
    hints, status = semantic_hints(
        ["Kubernetes required"], ["Docker experience"], root=tmp_path
    )
    assert hints == {}
    assert status["available"] is False
    assert status["model_downloads"] is False
    assert status["persisted_candidate_embeddings"] is False
