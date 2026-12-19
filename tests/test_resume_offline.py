"""Offline resume parser unit tests using a deterministic synthetic resume."""

from pathlib import Path

import pytest

from career_scout.resume import parse_resume

SYNTHETIC_RESUME = """\
# Alex Example

Software Engineer based in Pune, working remotely.

## Skills
Java, Spring Boot, PostgreSQL, MySQL, Docker, Kubernetes, Kafka, Redis, AWS, Python

## Experience
Senior Software Engineer at Example Labs (2022 - Present): Built Java and Spring Boot services with PostgreSQL and Docker on AWS.
Software Engineer at Sample Co (2020 - 2022): Delivered Java services and MySQL-backed APIs.

## Education
B.Tech Computer Science, Example University
"""


@pytest.fixture
def synthetic_resume(tmp_path):
    path = tmp_path / "resume.md"
    path.write_text(SYNTHETIC_RESUME, encoding="utf-8")
    return path


def test_parse_resume_offline(synthetic_resume, tmp_path):
    """A synthetic Markdown resume parses without markitdown or personal files."""
    result = parse_resume(synthetic_resume, cache_dir=tmp_path / "cache")

    assert result.success, f"Parse failed: {result.error}"
    profile = result.profile
    assert profile is not None
    assert profile.years_experience is not None and profile.years_experience > 0
    assert profile.seniority_band == "senior"
    for skill in ("Java", "Spring Boot", "PostgreSQL", "MySQL", "Docker"):
        assert skill in profile.skills + profile.core_skills
    assert "Java" in profile.core_skills


def test_parse_resume_caching(synthetic_resume, tmp_path):
    """Second parse of the same bytes is served from cache."""
    cache = tmp_path / "cache"
    result1 = parse_resume(synthetic_resume, cache_dir=cache)
    assert result1.success and not result1.cached

    result2 = parse_resume(synthetic_resume, cache_dir=cache)
    assert result2.success
    assert result2.cached
    assert result2.profile == result1.profile


def test_parse_unsupported_extension(tmp_path):
    """Unsupported extensions fail with a named reason."""
    path = tmp_path / "resume.xyz"
    path.write_text("dummy", encoding="utf-8")
    result = parse_resume(path, cache_dir=tmp_path / "cache")
    assert not result.success
    assert result.error.startswith("UNSUPPORTED_TYPE")


def test_parse_missing_file(tmp_path):
    """Missing files fail with a named reason."""
    result = parse_resume(tmp_path / "missing.pdf", cache_dir=tmp_path / "cache")
    assert not result.success
    assert result.error.startswith("FILE_NOT_FOUND")


def test_parse_pdf_uses_conversion_boundary(tmp_path, monkeypatch):
    """The .pdf branch goes through convert_document without shelling out here.

    markitdown itself is not invoked: the converter is replaced, which covers
    suffix dispatch, PDF page estimation inputs, and near-empty handling.
    """
    import career_scout.resume as resume_mod

    calls = []

    def fake_convert(path, **kwargs):
        calls.append(Path(path).suffix.lower())
        return SYNTHETIC_RESUME

    monkeypatch.setattr(resume_mod, "convert_document", fake_convert)
    pdf = tmp_path / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4\n/Type /Page\n/Count 1\n" + b"x" * 512)

    result = parse_resume(pdf, cache_dir=tmp_path / "cache")
    assert calls == [".pdf"]
    assert result.success, result.error
    assert "Java" in result.profile.skills


def test_parse_pdf_near_empty_output_is_named_failure(tmp_path, monkeypatch):
    import career_scout.resume as resume_mod

    monkeypatch.setattr(resume_mod, "convert_document", lambda path, **kwargs: "tiny")
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.4\n/Type /Page\n" + b"x" * 512)

    result = parse_resume(pdf, cache_dir=tmp_path / "cache")
    assert not result.success
    assert result.error.startswith("NEAR_EMPTY_OUTPUT")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
