"""Bounded, local resume ingestion into traceable structured evidence.

Supported inputs: plain text, Markdown and structured JSON directly; PDF and
DOCX through the existing optional markitdown bridge
(:func:`career_scout.resume.convert_document`). No OCR is attempted, no model is
downloaded, and no macro, script, link or external reference is ever executed.

Safety properties:

* file size, page count, archive entry count, decompressed size and compression
  ratio are bounded before any parsing;
* only regular files are read (a symlink is resolved once, then bounded);
* extracted text length is bounded and truncated text is reported;
* documents are treated as data. Nothing in a document can change the parser's
  behaviour or issue an instruction.
"""

from __future__ import annotations

import hashlib
import json
import re
import zipfile
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from career_scout.appintel.models import (
    EmploymentPeriod,
    Evidence,
    ExtractedResume,
    PartialDate,
    SourceRef,
    make_evidence_id,
)
from career_scout.models import normalize_skill
from career_scout.skills import canonicalize_skill, extract_skills_from_text

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_TEXT_CHARS = 200_000
MAX_LINES = 20_000
MAX_PDF_PAGES = 200
MAX_ZIP_ENTRIES = 5_000
MAX_DECOMPRESSED_BYTES = 100 * 1024 * 1024
MAX_COMPRESSION_RATIO = 200
MAX_JSON_DEPTH = 20
MAX_JSON_ITEMS = 50_000

SUPPORTED_SUFFIXES = frozenset({".txt", ".md", ".markdown", ".json", ".pdf", ".docx"})
_TEXT_SUFFIXES = frozenset({".txt", ".md", ".markdown"})

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE_CANDIDATE_RE = re.compile(r"(?<!\d)\+?\d[\d ().-]{7,}\d(?!\d)")
_LINKEDIN_RE = re.compile(r"linkedin\.com/", re.IGNORECASE)
_GITHUB_RE = re.compile(r"github\.com/", re.IGNORECASE)
_HEADER_LOCATION_RE = re.compile(
    r"\b([A-Z][a-zA-Z .'-]{1,30},\s*[A-Z][a-zA-Z .'-]{1,30})\b"
)
_LOCATION_STOPWORDS = (
    "university",
    "college",
    "institute",
    "school",
    "inc",
    "ltd",
    "llc",
)

_MONTH_NAMES = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}
_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|"
    r"dec(?:ember)?)"
)
_DATE_TOKEN = rf"(?:{_MONTH}\.?\s+['’]?\d{{2,4}}|\d{{1,2}}/\d{{4}}|\d{{4}})"
_PRESENT = r"(?:present|current|now|today|ongoing)"
_RANGE_RE = re.compile(
    rf"(?P<start>{_DATE_TOKEN})\s*(?:-|–|—|to|until|through)\s*"
    rf"(?P<end>{_PRESENT}|{_DATE_TOKEN})",
    re.IGNORECASE,
)
_DATEISH_RE = re.compile(
    rf"{_DATE_TOKEN}\s*(?:-|–|—|to|until)\s*{_DATE_TOKEN}", re.IGNORECASE
)
_METRIC_RE = re.compile(
    r"(?<![\w.])\d[\d,]*(?:\.\d+)?\s*"
    r"(?:%|percent\b|x\b|times\b|users?|customers?|clients?|requests?|rps\b|qps\b|"
    r"ms\b|milliseconds?\b|seconds?\b|minutes?\b|hours?\b|days?|weeks?|months?|"
    r"years?\b|k\b|m\b|million\b|billion\b|USD|\$|₹|€|GB\b|MB\b|TB\b)",
    re.IGNORECASE,
)
_LOCATION_STATEMENT = re.compile(
    r"\b(?:based in|located in|residing in|location\s*:)\s*([A-Z][\w .,'/-]{1,60})",
    re.IGNORECASE,
)
_AUTH_STATEMENT = re.compile(
    r"\b(?:authori[sz]ed to work|work authori[sz]ation|require(?:s|d)? sponsorship|"
    r"citizen of|permanent resident|visa status)\b[^.\n]{0,80}",
    re.IGNORECASE,
)

_SECTION_ALIASES: dict[str, set[str]] = {
    "skills": {
        "skills",
        "technical skills",
        "core skills",
        "technologies",
        "tech stack",
        "skill set",
        "technical proficiencies",
        "competencies",
    },
    "experience": {
        "experience",
        "work experience",
        "employment",
        "professional experience",
        "work history",
        "employment history",
        "career history",
    },
    "education": {"education", "academic background", "academics", "qualifications"},
    "certification": {
        "certifications",
        "certificates",
        "licenses",
        "certification",
        "licenses & certifications",
    },
    "project": {
        "projects",
        "personal projects",
        "selected projects",
        "project experience",
        "side projects",
    },
    "achievement": {"achievements", "awards", "honors", "accomplishments"},
    "summary": {"summary", "profile", "objective", "about", "professional summary"},
    "contact": {"contact", "contact information"},
}
_EXPECTED_KINDS = {
    "skills": "skill",
    "experience": "experience",
    "education": "education",
    "certification": "certification",
    "project": "project",
}


class ResumeIngestError(Exception):
    """A fatal ingestion problem with a stable machine-readable code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}


@dataclass
class _Line:
    number: int
    text: str
    section: str = "body"


def _normalise_heading(raw: str) -> str:
    text = raw.strip().lstrip("#").strip().rstrip(":").strip().lower()
    return re.sub(r"\s+", " ", text)


def _detect_heading(line: str) -> str | None:
    stripped = line.strip()
    if not stripped or len(stripped) > 60:
        return None
    if _RANGE_RE.search(stripped):
        return None
    if re.search(r"\d", stripped) and not stripped.startswith("#"):
        return None
    name = _normalise_heading(stripped)
    for section, aliases in _SECTION_ALIASES.items():
        if name in aliases:
            return section
    return None


def _assign_sections(lines: list[str]) -> list[_Line]:
    out: list[_Line] = []
    current = "body"
    for idx, raw in enumerate(lines, start=1):
        heading = _detect_heading(raw)
        if heading is not None:
            current = heading
            out.append(_Line(idx, raw, section="heading"))
            continue
        out.append(_Line(idx, raw, section=current))
    return out


def _parse_date_token(token: str) -> PartialDate | None:
    cleaned = token.strip().strip("()[]").strip(" .,'’").lower()
    if not cleaned:
        return None
    if re.fullmatch(r"\d{4}", cleaned):
        year = int(cleaned)
        return PartialDate(year=year, raw=token) if 1950 <= year <= 2100 else None
    match = re.fullmatch(r"(\d{1,2})/(\d{4})", cleaned)
    if match:
        month, year = int(match.group(1)), int(match.group(2))
        if 1 <= month <= 12 and 1950 <= year <= 2100:
            return PartialDate(year=year, month=month, raw=token)
        return None
    match = re.fullmatch(rf"({_MONTH})\.?\s+['’]?(\d{{2,4}})", cleaned)
    if match:
        month = _MONTH_NAMES.get(match.group(1)[:4].rstrip("."), None)
        if month is None:
            month = _MONTH_NAMES.get(match.group(1)[:3])
        year = int(match.group(2))
        if year < 100:
            year += 2000
        if month and 1950 <= year <= 2100:
            return PartialDate(year=year, month=month, raw=token)
    return None


def _parse_iso_date(value: Any) -> PartialDate | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    match = re.fullmatch(r"(\d{4})-(\d{2})(?:-(\d{2}))?", text)
    if match:
        return PartialDate(
            year=int(match.group(1)),
            month=int(match.group(2)),
            day=int(match.group(3)) if match.group(3) else None,
            raw=text,
        )
    match = re.fullmatch(r"(\d{4})", text)
    if match:
        return PartialDate(year=int(match.group(1)), raw=text)
    return _parse_date_token(text)


def _split_title_employer(segment: str) -> tuple[str, str]:
    cleaned = re.sub(r"[()\[\]]", " ", segment)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ,|-–—•*")
    if not cleaned:
        return "", ""
    lower = cleaned.lower()
    for marker in (" at ", " @ "):
        pos = lower.find(marker)
        if pos >= 0:
            return cleaned[:pos].strip(), cleaned[pos + len(marker) :].strip()
    for marker in (" | ", " – ", " - "):
        if marker in cleaned:
            parts = [p.strip() for p in cleaned.split(marker) if p.strip()]
            if len(parts) >= 2:
                return parts[0], parts[1]
    return cleaned, ""


def _bounded_text(text: str) -> tuple[str, bool]:
    if len(text) <= MAX_TEXT_CHARS:
        return text, False
    return text[:MAX_TEXT_CHARS], True


def _looks_like_phone(value: str) -> bool:
    digits = sum(1 for char in value if char.isdigit())
    return 10 <= digits <= 15


def _redact_phone(match: re.Match[str]) -> str:
    return "[redacted-phone]" if _looks_like_phone(match.group(0)) else match.group(0)


def redact_contact_details(text: str) -> str:
    """Replace emails and phone-like digit runs before anything is stored."""
    redacted = _EMAIL_RE.sub("[redacted-email]", text)
    return _PHONE_CANDIDATE_RE.sub(_redact_phone, redacted)


def _contact_flags(text: str) -> dict[str, bool]:
    return {
        "email": bool(_EMAIL_RE.search(text)),
        "phone": any(
            _looks_like_phone(match.group(0))
            for match in _PHONE_CANDIDATE_RE.finditer(text)
        ),
        "linkedin": bool(_LINKEDIN_RE.search(text)),
        "github": bool(_GITHUB_RE.search(text)),
    }


_SKILL_LABELS = frozenset(
    {
        "languages",
        "frameworks",
        "tools",
        "databases",
        "cloud",
        "platforms",
        "libraries",
        "soft skills",
        "technical skills",
        "other",
    }
)


def _skill_key(value: str) -> str:
    return (canonicalize_skill(value) or value).strip().lower()


def _skill_display(skill: str, text: str) -> str:
    """Best display spelling: alias map first, then the document's own casing."""
    normalized = normalize_skill(skill)
    if normalized.lower() != skill.lower():
        return normalized
    match = re.search(
        rf"(?<![A-Za-z0-9]){re.escape(skill)}(?![A-Za-z0-9])", text, re.IGNORECASE
    )
    if match:
        return match.group(0)
    return normalized


def _evidence(
    kind: str,
    value: str,
    source: SourceRef,
    *,
    status: str = "explicit",
    excerpt: str = "",
    metadata: dict[str, object] | None = None,
) -> Evidence:
    clean_value = " ".join(value.split())
    return Evidence(
        evidence_id=make_evidence_id(kind, clean_value, source),
        kind=kind,
        value=clean_value,
        status=status,
        source=source,
        excerpt=(excerpt or clean_value)[:400],
        metadata=dict(metadata or {}),
    )


# --------------------------------------------------------------------------------------
# Bounded document reading
# --------------------------------------------------------------------------------------


def _check_docx_archive(path: Path) -> list[str]:
    warnings: list[str] = []
    if not zipfile.is_zipfile(path):
        raise ResumeIngestError(
            "DOCX_INVALID", "The document is not a valid DOCX zip archive."
        )
    try:
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_ZIP_ENTRIES:
                raise ResumeIngestError(
                    "ARCHIVE_TOO_LARGE", "The document archive has too many entries."
                )
            total = sum(info.file_size for info in infos)
            compressed = sum(info.compress_size for info in infos) or 1
            if total > MAX_DECOMPRESSED_BYTES:
                raise ResumeIngestError(
                    "ARCHIVE_TOO_LARGE", "The document expands beyond the size limit."
                )
            if total / compressed > MAX_COMPRESSION_RATIO:
                raise ResumeIngestError(
                    "DECOMPRESSION_BOMB", "The document compression ratio is unsafe."
                )
            if any(info.flag_bits & 0x1 for info in infos):
                raise ResumeIngestError(
                    "DOCX_ENCRYPTED", "Encrypted documents are not supported."
                )
            names = {info.filename for info in infos}
            if "word/document.xml" not in names or "[Content_Types].xml" not in names:
                raise ResumeIngestError(
                    "DOCX_INVALID",
                    "The DOCX archive is missing its main document part.",
                )
            if any(name.endswith(("vbaProject.bin", ".bin")) for name in names):
                warnings.append("embedded_macro_or_binary_ignored")
            if any(name.startswith("word/embeddings/") for name in names):
                warnings.append("embedded_objects_ignored")
    except zipfile.BadZipFile as exc:
        raise ResumeIngestError("DOCX_INVALID", "The DOCX archive is corrupt.") from exc
    return warnings


def _pdf_page_estimate(data: bytes) -> int | None:
    counts = [int(m) for m in re.findall(rb"/Count\s+(\d{1,5})", data)]
    objects = len(re.findall(rb"/Type\s*/Page[^s]", data))
    plausible = max([*counts, objects])
    return plausible if 1 <= plausible <= MAX_PDF_PAGES * 10 else None


def _read_source(
    path: str | Path,
    *,
    timeout: float,
    home: Path | None,
    markitdown_cmd: list[str] | None,
) -> tuple[str, str, list[str], str]:
    src = Path(path).expanduser()
    if not src.exists():
        raise ResumeIngestError(
            "FILE_NOT_FOUND", "The selected document does not exist."
        )
    if src.is_symlink():
        src = src.resolve()
    try:
        src = src.resolve(strict=True)
    except OSError as exc:
        raise ResumeIngestError(
            "FILE_NOT_FOUND",
            f"The document could not be resolved ({type(exc).__name__}).",
        ) from exc
    if not src.is_file():
        raise ResumeIngestError(
            "NOT_A_FILE", "The selected path is not a regular file."
        )
    suffix = src.suffix.lower()
    if suffix not in SUPPORTED_SUFFIXES:
        raise ResumeIngestError(
            "UNSUPPORTED_TYPE",
            f"Unsupported document type {suffix or '(none)'}; "
            f"supported: {', '.join(sorted(SUPPORTED_SUFFIXES))}.",
        )
    size = src.stat().st_size
    if size > MAX_FILE_BYTES:
        raise ResumeIngestError(
            "FILE_TOO_LARGE", f"The document exceeds the {MAX_FILE_BYTES} byte limit."
        )
    warnings: list[str] = []
    if suffix in _TEXT_SUFFIXES or suffix == ".json":
        try:
            data = src.read_bytes()
        except OSError as exc:
            raise ResumeIngestError(
                "READ_ERROR", f"The document could not be read ({type(exc).__name__})."
            ) from exc
        return (
            data.decode("utf-8", errors="replace"),
            suffix.lstrip("."),
            warnings,
            hashlib.sha256(data).hexdigest(),
        )
    if suffix == ".docx":
        warnings.extend(_check_docx_archive(src))
    data = b""
    if suffix == ".pdf":
        data = src.read_bytes()
        pages = _pdf_page_estimate(data)
        if pages is not None and pages > MAX_PDF_PAGES:
            raise ResumeIngestError(
                "TOO_MANY_PAGES", f"The PDF exceeds the {MAX_PDF_PAGES} page limit."
            )
    from career_scout.resume import convert_document

    try:
        text = convert_document(
            src, timeout=timeout, home=home, markitdown_cmd=markitdown_cmd
        )
    except Exception as exc:
        raise ResumeIngestError(
            "CONVERSION_FAILED",
            f"Could not convert the document to text ({type(exc).__name__}). "
            "Install the optional markitdown bridge for PDF/DOCX support.",
        ) from exc
    if not data:
        try:
            data = src.read_bytes()
        except OSError:
            data = text.encode("utf-8")
    return text, suffix.lstrip("."), warnings, hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------------------
# Text extraction
# --------------------------------------------------------------------------------------


def _parse_employment_line(line: str) -> tuple[EmploymentPeriod | None, bool]:
    match = _RANGE_RE.search(line)
    if not match:
        return None, bool(_DATEISH_RE.search(line))
    start = _parse_date_token(match.group("start"))
    end_raw = match.group("end")
    is_current = bool(re.fullmatch(_PRESENT, end_raw.strip(), re.IGNORECASE))
    end = None if is_current else _parse_date_token(end_raw)
    title, employer = _split_title_employer(
        line[: match.start()] + " " + line[match.end() :]
    )
    if start is None:
        return None, True
    return (
        EmploymentPeriod(
            title=title,
            employer=employer,
            start=start,
            end=end,
            is_current=is_current,
            raw=" ".join(line.split())[:300],
        ),
        False,
    )


def _extract_from_lines(
    lines: list[_Line], warnings: list[str]
) -> tuple[list[Evidence], list[EmploymentPeriod]]:
    evidence: list[Evidence] = []
    employments: list[EmploymentPeriod] = []
    skill_index: dict[str, int] = {}
    seen_metric_lines: set[str] = set()
    section_seen: dict[str, SourceRef] = {}
    previous_experience_line: _Line | None = None

    for item in lines:
        text = item.text.strip()
        if item.section == "heading":
            section_seen[item.section] = SourceRef("heading", item.number, item.number)
            continue
        if not text:
            continue
        source = SourceRef(item.section, item.number, item.number)

        if item.section == "skills":
            tokens = re.split(r"[,;|/•·]|\s{3,}", text)
            found = extract_skills_from_text(text)
            for token in tokens:
                token = token.strip(" -*•")
                if (
                    2 <= len(token) <= 40
                    and re.search(r"[A-Za-z]", token)
                    and not token.endswith(":")
                    and token.lower() not in _SKILL_LABELS
                ):
                    display = _skill_display(token, text)
                    if _skill_key(display) not in {_skill_key(s) for s in found}:
                        found.append(display)
            for skill in found:
                display = _skill_display(skill, text)
                key = _skill_key(display)
                if key in skill_index:
                    existing = evidence[skill_index[key]]
                    existing.metadata["mentions"] = (
                        int(existing.metadata.get("mentions", 1)) + 1
                    )
                    continue
                skill_index[key] = len(evidence)
                evidence.append(
                    _evidence(
                        "skill",
                        display,
                        source,
                        metadata={"mentions": 1, "section": item.section},
                    )
                )
            continue

        # Known skills mentioned outside the skills section are still explicit.
        for skill in extract_skills_from_text(text):
            key = _skill_key(skill)
            if key in skill_index:
                existing = evidence[skill_index[key]]
                existing.metadata["mentions"] = (
                    int(existing.metadata.get("mentions", 1)) + 1
                )
                continue
            skill_index[key] = len(evidence)
            evidence.append(
                _evidence(
                    "skill",
                    _skill_display(skill, text),
                    source,
                    metadata={"mentions": 1, "section": item.section},
                )
            )

        location_stmt = _LOCATION_STATEMENT.search(text)
        if location_stmt:
            evidence.append(
                _evidence(
                    "contact",
                    location_stmt.group(1).strip(" .,;"),
                    source,
                    metadata={"contact_type": "location"},
                )
            )
        elif (
            item.number <= 8
            and item.section in {"body", "contact", "summary"}
            and not re.search(r"\d", text)
        ):
            header_location = _HEADER_LOCATION_RE.search(text)
            if header_location and not any(
                word in header_location.group(1).lower() for word in _LOCATION_STOPWORDS
            ):
                evidence.append(
                    _evidence(
                        "contact",
                        header_location.group(1).strip(" .,;"),
                        source,
                        metadata={"contact_type": "location"},
                    )
                )
        auth_stmt = _AUTH_STATEMENT.search(text)
        if auth_stmt:
            evidence.append(
                _evidence(
                    "contact",
                    auth_stmt.group(0).strip(" .,;"),
                    source,
                    metadata={"contact_type": "work_authorization"},
                )
            )

        if item.section == "experience":
            period, ambiguous = _parse_employment_line(text)
            if period is not None:
                period.source = source
                ev = _evidence(
                    "experience",
                    text,
                    source,
                    metadata={
                        "title": period.title,
                        "employer": period.employer,
                        "start": period.start.to_dict() if period.start else None,
                        "end": period.end.to_dict() if period.end else None,
                        "is_current": period.is_current,
                    },
                )
                period.evidence_ids.append(ev.evidence_id)
                evidence.append(ev)
                employments.append(period)
                previous_experience_line = item
                continue
            if ambiguous:
                evidence.append(
                    _evidence(
                        "experience",
                        text,
                        source,
                        status="ambiguous",
                        metadata={"reason": "unparseable_or_incomplete_dates"},
                    )
                )
                warnings.append("ambiguous_experience_dates")
                previous_experience_line = item
                continue
            # A title/employer line immediately above a dated line belongs to it.
            metadata: dict[str, object] = {}
            if previous_experience_line is not None and not any(
                p.raw == previous_experience_line.text.strip() for p in employments
            ):
                metadata["context"] = previous_experience_line.text.strip()
            evidence.append(
                _evidence(
                    "experience",
                    text,
                    source,
                    status="explicit",
                    metadata={**metadata, "dates": "not_stated"},
                )
            )
            previous_experience_line = item
            continue

        if item.section == "education":
            evidence.append(
                _evidence(
                    "education",
                    text,
                    source,
                    metadata={"degree_level": _degree_level(text)},
                )
            )
        elif item.section == "certification":
            evidence.append(_evidence("certification", text, source))
        elif item.section == "project":
            evidence.append(
                _evidence(
                    "project",
                    text,
                    source,
                    metadata={"unclear": _unclear_project_description(text)},
                )
            )
        elif item.section == "achievement":
            evidence.append(_evidence("achievement", text, source))
        elif item.section == "summary":
            evidence.append(_evidence("summary", text, source))

        metric_key = f"{item.number}"
        if metric_key not in seen_metric_lines and _METRIC_RE.search(text):
            seen_metric_lines.add(metric_key)
            evidence.append(
                _evidence(
                    "metric",
                    text,
                    source,
                    metadata={"section": item.section, "kind": "quantitative_claim"},
                )
            )

    # A section heading with nothing readable under it is unknown information,
    # never an empty-but-fine section.
    present = {i.section for i in lines if i.section != "heading"}
    for section, kind in _EXPECTED_KINDS.items():
        if section in present and not any(e.kind == kind for e in evidence):
            evidence.append(
                Evidence(
                    evidence_id=make_evidence_id(
                        "unknown", section, SourceRef(section, 0, 0)
                    ),
                    kind="unknown",
                    value=f"{section}: section present but no entries could be read",
                    status="unknown",
                    source=SourceRef(section, 0, 0),
                    excerpt="",
                    metadata={"expected_kind": kind},
                )
            )
            warnings.append(f"section_unreadable:{section}")

    return evidence, employments


_DEGREE_RE = re.compile(
    r"\b(ph\.?d|doctorate|master|m\.?s\.?|m\.?tech|mba|bachelor|b\.?s\.?|b\.?tech|"
    r"b\.?e\.?|diploma|associate|high school)\b",
    re.IGNORECASE,
)


def _degree_level(text: str) -> str:
    match = _DEGREE_RE.search(text)
    if not match:
        return "unknown"
    token = match.group(1).lower().replace(".", "")
    if token.startswith(("ph", "doctor")):
        return "doctorate"
    if token.startswith(("master", "ms", "mtech", "mba")):
        return "master"
    if token.startswith(("bachelor", "bs", "btech", "be")):
        return "bachelor"
    if token == "diploma":
        return "diploma"
    if token == "associate":
        return "associate"
    return "school"


def _unclear_project_description(text: str) -> bool:
    words = text.split()
    if len(words) < 5:
        return True
    return not bool(extract_skills_from_text(text)) and not _METRIC_RE.search(text)


def extract_resume_text(
    text: str,
    *,
    fmt: str = "text",
    warnings: list[str] | None = None,
    source_sha256: str = "",
) -> ExtractedResume:
    """Extract structured evidence from already-converted resume text."""
    out_warnings = list(warnings or [])
    bounded, truncated = _bounded_text(text.replace("\r\n", "\n").replace("\r", "\n"))
    if truncated:
        out_warnings.append("text_truncated")
    contact = _contact_flags(bounded)
    redacted = redact_contact_details(bounded)
    raw_lines = redacted.split("\n")[:MAX_LINES]
    if len(redacted.split("\n")) > MAX_LINES:
        out_warnings.append("line_limit_reached")
    lines = _assign_sections(raw_lines)
    if not any(i.section != "body" for i in lines):
        out_warnings.append("no_recognised_sections")
    evidence, employments = _extract_from_lines(lines, out_warnings)
    if not any(e.kind == "experience" for e in evidence) and not any(
        e.kind == "education" for e in evidence
    ):
        out_warnings.append("incomplete_document")
    for period in employments:
        if period.start is not None and not period.start.is_complete:
            out_warnings.append("approximate_employment_dates")
            break

    digest = hashlib.sha256(redacted.encode("utf-8")).hexdigest()
    dedup_warnings = list(dict.fromkeys(out_warnings))
    sections = sorted(
        {item.section for item in lines if item.section not in {"heading", "body"}}
    )
    return ExtractedResume(
        format=fmt,
        text_sha256=digest,
        text_chars=len(bounded),
        evidence=evidence,
        employments=employments,
        warnings=dedup_warnings,
        contact_flags=contact,
        truncated=truncated,
        text=redacted,
        sections=sections,
        source_sha256=source_sha256,
    )


# --------------------------------------------------------------------------------------
# Structured JSON resumes
# --------------------------------------------------------------------------------------


def _walk_json(value: Any, path: str, depth: int, counter: list[int]) -> None:
    if depth > MAX_JSON_DEPTH:
        raise ResumeIngestError(
            "JSON_TOO_DEEP", "The structured resume is too deeply nested."
        )
    counter[0] += 1
    if counter[0] > MAX_JSON_ITEMS:
        raise ResumeIngestError(
            "JSON_TOO_LARGE", "The structured resume has too many items."
        )
    if isinstance(value, dict):
        for key, item in value.items():
            _walk_json(item, f"{path}.{key}", depth + 1, counter)
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            _walk_json(item, f"{path}[{idx}]", depth + 1, counter)


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _json_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, dict):
        parts = [
            str(value[k])
            for k in ("name", "title", "institution", "issuer")
            if value.get(k)
        ]
        return " ".join(parts) if parts else json.dumps(value, ensure_ascii=False)[:200]
    return json.dumps(value, ensure_ascii=False)[:200]


def _extract_json_resume(
    raw_text: str, warnings: list[str]
) -> tuple[list[Evidence], list[EmploymentPeriod]]:
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ResumeIngestError(
            "JSON_INVALID", f"The structured resume is not valid JSON ({exc.msg})."
        ) from exc
    _walk_json(data, "$", 0, [0])
    if not isinstance(data, dict):
        raise ResumeIngestError(
            "JSON_INVALID", "The structured resume must be an object."
        )
    evidence: list[Evidence] = []
    employments: list[EmploymentPeriod] = []
    source = SourceRef("json", 0, 0)

    def add(kind: str, value: str, path: str, **meta: object) -> None:
        clean = redact_contact_details(value)
        if not clean.strip():
            return
        safe_meta = {
            key: (redact_contact_details(item) if isinstance(item, str) else item)
            for key, item in meta.items()
        }
        evidence.append(
            _evidence(
                kind,
                clean,
                source,
                metadata={"json_path": path, **safe_meta},
            )
        )

    skills_raw = data.get("skills")
    skill_values: list[str] = []
    if isinstance(skills_raw, list):
        for entry in skills_raw:
            if isinstance(entry, dict):
                skill_values.extend(str(x) for x in _as_list(entry.get("keywords")))
                if entry.get("name"):
                    skill_values.append(str(entry["name"]))
            else:
                skill_values.append(_json_text(entry))
    elif skills_raw:
        skill_values.append(_json_text(skills_raw))
    for value in skill_values:
        for skill in extract_skills_from_text(value) or [canonicalize_skill(value)]:
            if skill:
                add("skill", _skill_display(skill, value), "$.skills", mentions=1)
    if not skill_values:
        warnings.append("json_field_missing:skills")

    work = data.get("work") or data.get("experience") or data.get("employment")
    for idx, entry in enumerate(_as_list(work)):
        if not isinstance(entry, dict):
            add("experience", _json_text(entry), f"$.work[{idx}]")
            continue
        title = str(entry.get("position") or entry.get("title") or "")
        employer = str(
            entry.get("name") or entry.get("company") or entry.get("employer") or ""
        )
        summary = str(entry.get("summary") or "")
        value = " at ".join(x for x in (title, employer) if x) or summary
        start = _parse_iso_date(entry.get("startDate"))
        end = _parse_iso_date(entry.get("endDate"))
        is_current = (
            bool(entry.get("current"))
            or str(entry.get("endDate", "")).lower() in {"present", "current", ""}
            and not end
        )
        add(
            "experience",
            value or summary or f"work entry {idx}",
            f"$.work[{idx}]",
            title=title,
            employer=employer,
            start=start.to_dict() if start else None,
            end=end.to_dict() if end else None,
        )
        if start is not None:
            ev = evidence[-1]
            employments.append(
                EmploymentPeriod(
                    title=title,
                    employer=employer,
                    start=start,
                    end=end,
                    is_current=is_current,
                    evidence_ids=[ev.evidence_id],
                    source=source,
                    raw=value[:300],
                )
            )
        for highlight in _as_list(entry.get("highlights")):
            add("achievement", _json_text(highlight), f"$.work[{idx}].highlights")
    if not work:
        warnings.append("json_field_missing:work")

    for idx, entry in enumerate(_as_list(data.get("education"))):
        if isinstance(entry, dict):
            parts = [
                str(entry.get(k))
                for k in ("studyType", "area", "institution")
                if entry.get(k)
            ]
            add(
                "education",
                ", ".join(parts) or _json_text(entry),
                f"$.education[{idx}]",
                degree_level=_degree_level(" ".join(parts)),
            )
        else:
            add("education", _json_text(entry), f"$.education[{idx}]")

    for section, kind in (
        ("certificates", "certification"),
        ("certifications", "certification"),
        ("projects", "project"),
        ("awards", "achievement"),
        ("achievements", "achievement"),
    ):
        for idx, entry in enumerate(_as_list(data.get(section))):
            if isinstance(entry, dict):
                value = str(
                    entry.get("title")
                    or entry.get("name")
                    or entry.get("award")
                    or entry.get("summary")
                    or _json_text(entry)
                )
                description = str(entry.get("description") or "")
                if description and description not in value:
                    value = f"{value}: {description}"
            else:
                value = _json_text(entry)
            add(kind, value, f"$.{section}[{idx}]")

    basics = data.get("basics")
    if isinstance(basics, dict):
        summary = basics.get("summary")
        if summary:
            add("summary", str(summary), "$.basics.summary")
    return evidence, employments


# --------------------------------------------------------------------------------------
# Public entry point
# --------------------------------------------------------------------------------------


def ingest_resume(
    path: str | Path,
    *,
    today: date | None = None,
    timeout: float = 60.0,
    home: Path | None = None,
    markitdown_cmd: list[str] | None = None,
) -> ExtractedResume:
    """Read one bounded document and return structured evidence.

    Raises :class:`ResumeIngestError` for fatal problems and returns warnings for
    recoverable ones (scanned PDF, unsupported layout, incomplete document).
    """
    raw_text, fmt, warnings, source_sha256 = _read_source(
        path, timeout=timeout, home=home, markitdown_cmd=markitdown_cmd
    )
    if fmt == "pdf":
        lowered = raw_text.lower()
        words = len(raw_text.split())
        if words < 40 or "scanned" in lowered and words < 200:
            warnings.append("scanned_pdf_suspected_no_ocr")
    if fmt == "json":
        bounded, truncated = _bounded_text(raw_text)
        if truncated:
            warnings.append("text_truncated")
        evidence, employments = _extract_json_resume(bounded, warnings)
        redacted = redact_contact_details(bounded)
        return ExtractedResume(
            format=fmt,
            text_sha256=hashlib.sha256(redacted.encode("utf-8")).hexdigest(),
            text_chars=len(redacted),
            evidence=evidence,
            employments=employments,
            warnings=list(dict.fromkeys(warnings)),
            contact_flags=_contact_flags(raw_text),
            truncated=truncated,
            text=redacted,
            sections=sorted({ev.kind for ev in evidence if ev.kind != "unknown"}),
            source_sha256=source_sha256,
        )
    return extract_resume_text(
        raw_text, fmt=fmt, warnings=warnings, source_sha256=source_sha256
    )
