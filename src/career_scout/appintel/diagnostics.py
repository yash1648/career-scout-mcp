"""Deterministic ATS-oriented resume diagnostics.

The report separates what was actually observed in the parsed document
(``observation``) from general formatting advice (``recommendation``). It makes
no claim of compatibility with any particular ATS vendor and never recommends
keyword stuffing, hidden text, misleading titles, or fabricated qualifications.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date

from career_scout.appintel.matching import MatchReport
from career_scout.appintel.models import ExtractedResume, merge_employment_periods

_SEVERITIES = ("high", "medium", "low", "info")
_STOPWORDS = frozenset(
    ["the", "and", "for", "with", "from", "that", "this", "have", "has", "was", "were", "are", "you", "your", "our", "using", "used", "over", "into", "across", "built", "team", "work", "role", "job"]
)
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z+#.-]{2,}")
_YEARS_CLAIM = re.compile(r"(\d{1,2})\+?\s*(?:years?|yrs?)\b", re.IGNORECASE)
_SUPERLATIVE = re.compile(
    r"\b(expert|guru|ninja|rockstar|world[- ]class|best[- ]in[- ]class)\b",
    re.IGNORECASE,
)

NOTE = (
    "These checks are deterministic heuristics over the extracted text. They are "
    "not a score from any ATS vendor and do not predict hiring outcomes."
)


@dataclass
class Finding:
    finding_id: str
    category: str
    severity: str
    kind: str  # observation | recommendation
    message: str
    evidence_ids: list[str] = field(default_factory=list)
    location: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "finding_id": self.finding_id,
            "category": self.category,
            "severity": self.severity,
            "kind": self.kind,
            "message": self.message,
            "evidence_ids": list(self.evidence_ids),
            "location": self.location,
        }


@dataclass
class DiagnosticReport:
    findings: list[Finding]
    observations: int
    recommendations: int
    note: str = NOTE

    def to_dict(self) -> dict[str, object]:
        return {
            "findings": [f.to_dict() for f in self.findings],
            "observations": self.observations,
            "recommendations": self.recommendations,
            "severity_counts": dict(Counter(f.severity for f in self.findings)),
            "note": self.note,
        }


def _finding(
    category: str,
    severity: str,
    kind: str,
    message: str,
    *,
    evidence_ids: list[str] | None = None,
    location: str = "",
) -> Finding:
    raw = f"{category}|{kind}|{message}"
    return Finding(
        finding_id="diag-" + hashlib.sha256(raw.encode()).hexdigest()[:12],
        category=category,
        severity=severity,
        kind=kind,
        message=message,
        evidence_ids=list(evidence_ids or []),
        location=location,
    )


def _date_style(raw: str) -> str:
    if re.search(r"\b\d{1,2}/\d{4}\b", raw):
        return "numeric_month_year"
    if re.search(r"[A-Za-z]{3,9}\.?\s+['’]?\d{2,4}", raw):
        return "month_name_year"
    if re.search(r"\b\d{4}\b", raw):
        return "year_only"
    return "other"


def _heading_findings(resume: ExtractedResume) -> list[Finding]:
    out: list[Finding] = []
    present = set(resume.sections)
    content = {ev.kind for ev in resume.evidence}
    for section, kind in (
        ("skills", "skill"),
        ("experience", "experience"),
        ("education", "education"),
    ):
        if section in present:
            continue
        if kind in content:
            out.append(
                _finding(
                    "headings",
                    "medium",
                    "recommendation",
                    f"{section.title()} content was found but no clear "
                    f"'{section.title()}' heading was detected; add an explicit "
                    "standard heading.",
                )
            )
        else:
            out.append(
                _finding(
                    "headings",
                    "high",
                    "observation",
                    f"No {section} section or {kind} evidence was detected.",
                )
            )
    return out


def _date_findings(resume: ExtractedResume, today: date) -> list[Finding]:
    styles = {_date_style(p.raw) for p in resume.employments}
    styles.discard("other")
    out: list[Finding] = []
    if len(styles) > 1:
        out.append(
            _finding(
                "dates",
                "medium",
                "observation",
                "Employment dates use more than one format: "
                + ", ".join(sorted(styles))
                + ".",
            )
        )
    for period in resume.employments:
        if period.start is not None and not period.start.is_complete:
            out.append(
                _finding(
                    "dates",
                    "low",
                    "observation",
                    f"Role at {period.employer or period.title or 'unknown'} has a "
                    "year-only start date; duration is approximate.",
                    evidence_ids=period.evidence_ids,
                    location=period.source.label() if period.source else "",
                )
            )
    totals = merge_employment_periods(resume.employments, today=today)
    if totals.overlaps_merged:
        out.append(
            _finding(
                "dates",
                "info",
                "observation",
                f"{totals.overlaps_merged} overlapping employment period(s) were "
                "merged so experience is not double-counted.",
            )
        )
    if totals.skipped_periods:
        out.append(
            _finding(
                "dates",
                "low",
                "observation",
                f"{totals.skipped_periods} employment entr(ies) had no usable dates.",
            )
        )
    return out


def _duplicate_findings(resume: ExtractedResume) -> list[Finding]:
    counts: Counter[str] = Counter()
    for raw in resume.text.splitlines():
        line = " ".join(raw.lower().split())
        if len(line) >= 20:
            counts[line] += 1
    duplicates = [line for line, count in counts.items() if count > 1]
    if not duplicates:
        return []
    return [
        _finding(
            "duplication",
            "medium",
            "observation",
            f"{len(duplicates)} repeated line(s) detected; for example: "
            f"{duplicates[0][:80]!r}.",
        )
    ]


def _repetition_findings(resume: ExtractedResume) -> list[Finding]:
    out: list[Finding] = []
    for ev in resume.evidence:
        if ev.kind != "skill":
            continue
        mentions = int(ev.metadata.get("mentions", 1) or 1)
        if mentions >= 6:
            out.append(
                _finding(
                    "repetition",
                    "low",
                    "recommendation",
                    f"Skill '{ev.value}' appears {mentions} times; vary the wording "
                    "and keep repetition purposeful.",
                    evidence_ids=[ev.evidence_id],
                )
            )
    words = Counter(
        w.lower() for w in _WORD_RE.findall(resume.text) if w.lower() not in _STOPWORDS
    )
    for word, count in words.most_common(3):
        if count >= 12:
            out.append(
                _finding(
                    "repetition",
                    "low",
                    "recommendation",
                    f"Term '{word}' appears {count} times; check it is not "
                    "keyword stuffing.",
                )
            )
    return out


def _project_findings(resume: ExtractedResume) -> list[Finding]:
    return [
        _finding(
            "projects",
            "low",
            "recommendation",
            f"Project description is unclear or very short: {ev.value[:100]!r}. "
            "State the problem, your role, the technology and the outcome.",
            evidence_ids=[ev.evidence_id],
            location=ev.source.label(),
        )
        for ev in resume.evidence
        if ev.kind == "project" and ev.metadata.get("unclear")
    ][:10]


def _unsupported_claim_findings(resume: ExtractedResume, today: date) -> list[Finding]:
    out: list[Finding] = []
    totals = merge_employment_periods(resume.employments, today=today)
    has_dates = bool(resume.employments)
    for match in _YEARS_CLAIM.finditer(resume.text):
        claimed = int(match.group(1))
        if has_dates and claimed > totals.max_years + 1:
            out.append(
                _finding(
                    "unsupported_claims",
                    "high",
                    "observation",
                    f"The document claims {claimed} years of experience, but dated "
                    f"roles support at most {totals.max_years:g} years. Reconcile "
                    "before applying.",
                )
            )
            break
    for match in _SUPERLATIVE.finditer(resume.text):
        out.append(
            _finding(
                "unsupported_claims",
                "low",
                "recommendation",
                f"Superlative '{match.group(1)}' is not evidence. Replace it with a "
                "specific, traceable achievement.",
            )
        )
        break
    ambiguous = [ev for ev in resume.evidence if ev.status == "ambiguous"]
    if ambiguous:
        out.append(
            _finding(
                "unsupported_claims",
                "medium",
                "observation",
                f"{len(ambiguous)} claim(s) could not be parsed confidently and are "
                "marked ambiguous.",
                evidence_ids=[ev.evidence_id for ev in ambiguous][:10],
            )
        )
    return out


def _contact_findings(resume: ExtractedResume) -> list[Finding]:
    out: list[Finding] = []
    labels = {
        "email": "email address",
        "phone": "phone number",
        "linkedin": "LinkedIn profile",
        "github": "GitHub profile",
    }
    for key, label in labels.items():
        if not resume.contact_flags.get(key):
            severity = "medium" if key in {"email", "phone"} else "low"
            out.append(
                _finding(
                    "contact",
                    severity,
                    "observation",
                    f"No {label} detected (values are never stored or returned).",
                )
            )
    return out


def _machine_readability_findings(resume: ExtractedResume) -> list[Finding]:
    out: list[Finding] = []
    if resume.truncated:
        out.append(
            _finding(
                "machine_readability",
                "high",
                "observation",
                "The document exceeded the text limit and was truncated; the tail "
                "was not analysed.",
            )
        )
    for warning in resume.warnings:
        if warning.startswith("scanned_pdf"):
            out.append(
                _finding(
                    "machine_readability",
                    "high",
                    "observation",
                    "The PDF looks scanned or image-only and no OCR was attempted; "
                    "export a text-based PDF.",
                )
            )
        elif warning == "docx_archive_unreadable":
            out.append(
                _finding(
                    "machine_readability",
                    "medium",
                    "observation",
                    "The DOCX archive could not be inspected as a zip file.",
                )
            )
        elif warning.startswith("embedded_"):
            out.append(
                _finding(
                    "machine_readability",
                    "info",
                    "observation",
                    "Embedded macros or objects were ignored, never executed.",
                )
            )
    if resume.text_chars < 200:
        out.append(
            _finding(
                "machine_readability",
                "high",
                "observation",
                "Very little text could be extracted; the document may be image-based.",
            )
        )
    if "\t" in resume.text:
        out.append(
            _finding(
                "machine_readability",
                "medium",
                "observation",
                "Tab characters suggest a multi-column or table layout that often "
                "extracts out of reading order.",
            )
        )
    long_lines = [line for line in resume.text.splitlines() if len(line) > 300]
    if long_lines:
        out.append(
            _finding(
                "machine_readability",
                "low",
                "observation",
                f"{len(long_lines)} very long line(s) detected; use short bullets.",
            )
        )
    return out


def _requirement_findings(
    match_report: MatchReport | None,
) -> list[Finding]:
    if match_report is None:
        return []
    out: list[Finding] = []
    for match in match_report.matches:
        if not match.counts_toward_mandatory:
            continue
        if match.status == "unknown":
            names = [" or ".join(group) for group in match.requirement.skills] or [
                match.requirement.text[:80]
            ]
            out.append(
                _finding(
                    "requirement_coverage",
                    "medium",
                    "observation",
                    f"Mandatory requirement has no resume evidence (unknown, not "
                    f"missing): {', '.join(names)}.",
                )
            )
    return out[:15]


def diagnose_resume(
    resume: ExtractedResume,
    *,
    today: date,
    match_report: MatchReport | None = None,
) -> DiagnosticReport:
    """Run every deterministic diagnostic and rank the findings."""
    findings: list[Finding] = []
    findings.extend(_heading_findings(resume))
    findings.extend(_date_findings(resume, today))
    findings.extend(_duplicate_findings(resume))
    findings.extend(_repetition_findings(resume))
    findings.extend(_project_findings(resume))
    findings.extend(_unsupported_claim_findings(resume, today))
    findings.extend(_contact_findings(resume))
    findings.extend(_machine_readability_findings(resume))
    findings.extend(_requirement_findings(match_report))
    order = {sev: idx for idx, sev in enumerate(_SEVERITIES)}
    findings.sort(key=lambda f: (order.get(f.severity, 99), f.category))
    return DiagnosticReport(
        findings=findings,
        observations=sum(1 for f in findings if f.kind == "observation"),
        recommendations=sum(1 for f in findings if f.kind == "recommendation"),
    )
