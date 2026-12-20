"""Explainable application readiness.

Every numerical indicator exposes its numerator, denominator, assumptions and
missing-data handling. None of these numbers is a hiring probability, an ATS
acceptance probability, or a promise of an interview.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from career_scout.appintel.matching import MatchReport, RequirementMatch
from career_scout.appintel.models import Evidence, ExtractedResume

DISCLAIMER = (
    "Readiness is a deterministic coverage indicator over the text supplied. "
    "It is not a hiring probability, an ATS acceptance probability, or a "
    "guaranteed interview outcome."
)


@dataclass
class ReadinessComponent:
    name: str
    numerator: float
    denominator: float
    ratio: float | None
    explanation: str
    assumptions: list[str] = field(default_factory=list)
    missing_data: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "numerator": round(self.numerator, 2),
            "denominator": self.denominator,
            "ratio": round(self.ratio, 3) if self.ratio is not None else None,
            "explanation": self.explanation,
            "assumptions": list(self.assumptions),
            "missing_data": self.missing_data,
        }


@dataclass
class ChecklistItem:
    item: str
    status: str  # done | todo | blocked
    detail: str = ""
    evidence_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {
            "item": self.item,
            "status": self.status,
            "detail": self.detail,
            "evidence_ids": list(self.evidence_ids),
        }


@dataclass
class ReadinessReport:
    hard_eligibility: str
    hard_reasons: list[str]
    mandatory: ReadinessComponent
    preferred: ReadinessComponent
    evidence_completeness: ReadinessComponent
    confirmed_skill_gaps: list[str]
    unknown_qualifications: list[str]
    missing_documents: list[str]
    relevant_experience: list[dict[str, object]]
    relevant_projects: list[dict[str, object]]
    checklist: list[ChecklistItem]
    priority: str
    priority_reasons: list[str]
    assumptions: list[str]
    disclaimer: str = DISCLAIMER

    def to_dict(self) -> dict[str, object]:
        return {
            "hard_eligibility": self.hard_eligibility,
            "hard_reasons": list(self.hard_reasons),
            "components": {
                "mandatory_coverage": self.mandatory.to_dict(),
                "preferred_coverage": self.preferred.to_dict(),
                "evidence_completeness": self.evidence_completeness.to_dict(),
            },
            "confirmed_skill_gaps": list(self.confirmed_skill_gaps),
            "unknown_qualifications": list(self.unknown_qualifications),
            "missing_documents": list(self.missing_documents),
            "relevant_experience": list(self.relevant_experience),
            "relevant_projects": list(self.relevant_projects),
            "checklist": [item.to_dict() for item in self.checklist],
            "priority": self.priority,
            "priority_reasons": list(self.priority_reasons),
            "assumptions": list(self.assumptions),
            "disclaimer": self.disclaimer,
        }


def _coverage(
    name: str, matches: list[RequirementMatch], *, half_credit_partial: bool
) -> ReadinessComponent:
    total = len(matches)
    if total == 0:
        return ReadinessComponent(
            name=name,
            numerator=0,
            denominator=0,
            ratio=None,
            explanation="No requirements of this class were extracted.",
            missing_data="nothing to measure",
        )
    matched = sum(1 for m in matches if m.status == "matched")
    partial = sum(1 for m in matches if m.status == "partially_matched")
    unknown = sum(1 for m in matches if m.status == "unknown")
    numerator = matched + (0.5 * partial if half_credit_partial else 0)
    return ReadinessComponent(
        name=name,
        numerator=numerator,
        denominator=total,
        ratio=numerator / total,
        explanation=(
            f"{matched} matched, {partial} partial, {unknown} unknown of {total}. "
            "Unknown requirements stay in the denominator and count as uncovered."
        ),
        assumptions=[
            "Each requirement counts once; alternative groups count once.",
            "A partial match is worth half only when half credit is enabled.",
        ],
        missing_data=(
            f"{unknown} requirement(s) lack candidate evidence." if unknown else None
        ),
    )


def _completeness(matches: list[RequirementMatch]) -> ReadinessComponent:
    total = len(matches)
    unknown = sum(1 for m in matches if m.status == "unknown")
    if total == 0:
        return ReadinessComponent(
            "evidence_completeness", 0, 0, None, "No requirements to check."
        )
    return ReadinessComponent(
        name="evidence_completeness",
        numerator=total - unknown,
        denominator=total,
        ratio=(total - unknown) / total,
        explanation=(
            f"{total - unknown} of {total} mandatory requirements have some "
            "candidate evidence or an explicit incompatibility."
        ),
        assumptions=["Unknown means no evidence was found, never confirmed absence."],
    )


def _relevant_items(
    resume: ExtractedResume, matched_skills: set[str], kind: str
) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    for ev in resume.evidence:
        if ev.kind != kind:
            continue
        haystack = f"{ev.value} {ev.excerpt}".lower()
        hits = [skill for skill in matched_skills if skill.lower() in haystack]
        if not hits and kind != "project":
            continue
        out.append(
            {
                "evidence_id": ev.evidence_id,
                "value": ev.value,
                "source": ev.source.label(),
                "related_skills": sorted(hits),
                "status": ev.status,
            }
        )
    return out[:20]


def _missing_documents(resume: ExtractedResume) -> list[str]:
    missing: list[str] = []
    if not resume.contact_flags.get("email"):
        missing.append("contact email not detected")
    if not resume.contact_flags.get("phone"):
        missing.append("contact phone not detected")
    return missing


def build_readiness(
    match_report: MatchReport,
    resume: ExtractedResume,
    *,
    prepared_documents: list[str] | None = None,
) -> ReadinessReport:
    matches = match_report.matches
    mandatory = [
        m for m in matches if m.counts_toward_mandatory and not m.requirement.negated
    ]
    preferred = [m for m in matches if m.counts_toward_preferred]

    mandatory_coverage = _coverage(
        "mandatory_coverage", mandatory, half_credit_partial=True
    )
    preferred_coverage = _coverage(
        "preferred_coverage", preferred, half_credit_partial=True
    )
    completeness = _completeness(mandatory)

    matched_skills = {
        skill
        for m in mandatory
        if m.status in {"matched", "partially_matched"}
        for group in m.requirement.skills
        for skill in group
        if m.evidence_ids
    }
    relevant_experience = _relevant_items(resume, matched_skills, "experience")
    relevant_projects = _relevant_items(resume, matched_skills, "project")

    unknown = list(dict.fromkeys(match_report.unknown_requirements))
    gaps = list(dict.fromkeys(match_report.confirmed_skill_gaps))
    missing_docs = _missing_documents(resume)
    prepared = set(prepared_documents or [])
    for doc in ("resume", "cover letter", "requirement report", "interview guide"):
        if doc not in prepared and doc != "resume":
            missing_docs.append(f"{doc} not prepared")
    if "resume" not in prepared:
        missing_docs.insert(0, "resume version not selected")

    checklist: list[ChecklistItem] = [
        ChecklistItem(
            "Resolve hard eligibility",
            "blocked"
            if match_report.hard_eligibility == "incompatible"
            else ("todo" if match_report.hard_eligibility == "unknown" else "done"),
            "; ".join(match_report.hard_reasons) or "No hard conflict detected.",
        ),
        ChecklistItem(
            "Confirm unknown qualifications",
            "todo" if unknown else "done",
            f"{len(unknown)} item(s) need candidate confirmation." if unknown else "",
        ),
        ChecklistItem(
            "Collect missing documents",
            "todo" if missing_docs else "done",
            ", ".join(missing_docs),
        ),
        ChecklistItem(
            "Tailor resume to matched requirements",
            "todo",
            ", ".join(sorted(matched_skills)) or "No matched skills to prioritise.",
        ),
        ChecklistItem(
            "Prepare cover letter from evidence",
            "todo" if "cover letter" not in prepared else "done",
            "Only evidence-backed statements are allowed.",
        ),
    ]

    if match_report.hard_eligibility == "incompatible":
        priority = "blocked"
        reasons = ["Explicit hard requirement is contradicted by candidate evidence."]
    elif (
        mandatory_coverage.ratio is not None
        and mandatory_coverage.ratio >= 0.7
        and completeness.ratio is not None
        and completeness.ratio >= 0.8
    ):
        priority = "high"
        reasons = [
            "Most mandatory requirements have evidence and no hard conflict was found."
        ]
    elif mandatory_coverage.ratio is not None and mandatory_coverage.ratio >= 0.4:
        priority = "medium"
        reasons = ["Partial mandatory coverage; several items need clarification."]
    else:
        priority = "low"
        reasons = ["Low mandatory coverage or too little candidate evidence to judge."]
    if unknown:
        reasons.append(
            f"{len(unknown)} requirement(s) are unknown, not missing; clarify before applying."
        )

    return ReadinessReport(
        hard_eligibility=match_report.hard_eligibility,
        hard_reasons=list(match_report.hard_reasons),
        mandatory=mandatory_coverage,
        preferred=preferred_coverage,
        evidence_completeness=completeness,
        confirmed_skill_gaps=gaps,
        unknown_qualifications=unknown,
        missing_documents=list(dict.fromkeys(missing_docs)),
        relevant_experience=relevant_experience,
        relevant_projects=relevant_projects,
        checklist=checklist,
        priority=priority,
        priority_reasons=reasons,
        assumptions=[
            "Experience is the union of dated roles; overlapping periods count once.",
            "Missing resume information is classified unknown, not missing.",
            "Skill similarity never overrides an explicit hard incompatibility.",
            "Readiness uses only the supplied resume and job text.",
        ],
    )


def evidence_references(evidence: list[Evidence]) -> list[dict[str, object]]:
    """Compact evidence index for reports and bundles."""
    return [
        {
            "evidence_id": ev.evidence_id,
            "kind": ev.kind,
            "value": ev.value,
            "status": ev.status,
            "source": ev.source.label(),
        }
        for ev in evidence
    ]


__all__ = [
    "DISCLAIMER",
    "ChecklistItem",
    "ReadinessComponent",
    "ReadinessReport",
    "build_readiness",
    "evidence_references",
]
