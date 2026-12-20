"""Map job requirements to candidate evidence with conservative statuses.

Status vocabulary: ``matched``, ``partially_matched``, ``confirmed_missing``,
``unknown``, ``explicitly_incompatible``.

An absent skill is never ``confirmed_missing``: a resume that does not mention a
technology is not evidence that the candidate cannot use it. ``explicitly
incompatible`` is reserved for claims the candidate's own evidence contradicts
(experience below an explicit minimum, an explicit authorization conflict).
Semantic similarity can add a hint, but never changes a status.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from career_scout.appintel.models import (
    EmploymentTotals,
    ExtractedResume,
    merge_employment_periods,
)
from career_scout.appintel.requirements import (
    Requirement,
    education_level_value,
)
from career_scout.skills import canonicalize_skill

MATCH_STATUSES = (
    "matched",
    "partially_matched",
    "confirmed_missing",
    "unknown",
    "explicitly_incompatible",
)
_HARD_KINDS = frozenset({"experience", "work_authorization", "location"})
_HARD_STATUSES = frozenset({"explicitly_incompatible"})


def skill_key(raw: str) -> str:
    canonical = canonicalize_skill(raw)
    return (canonical or raw).strip().lower()


@dataclass
class CandidateFacts:
    """Facts the candidate's own evidence supports, with the evidence IDs behind them."""

    skills: dict[str, list[str]] = field(default_factory=dict)
    locations: list[str] = field(default_factory=list)
    location_evidence: list[str] = field(default_factory=list)
    authorization_statements: list[str] = field(default_factory=list)
    authorization_evidence: list[str] = field(default_factory=list)
    highest_degree: str = "unknown"
    highest_degree_level: int = 0
    degree_evidence: list[str] = field(default_factory=list)
    employment_evidence: list[str] = field(default_factory=list)
    totals: EmploymentTotals | None = None

    @classmethod
    def from_resume(cls, resume: ExtractedResume, *, today: date) -> CandidateFacts:
        facts = cls()
        for ev in resume.evidence:
            if ev.kind == "skill" and ev.is_strong:
                facts.skills.setdefault(skill_key(ev.value), []).append(ev.evidence_id)
            elif ev.kind == "contact" and ev.is_strong:
                ctype = str(ev.metadata.get("contact_type", ""))
                if ctype == "location":
                    facts.locations.append(ev.value)
                    facts.location_evidence.append(ev.evidence_id)
                elif ctype == "work_authorization":
                    facts.authorization_statements.append(ev.value)
                    facts.authorization_evidence.append(ev.evidence_id)
            elif ev.kind == "education" and ev.is_strong:
                level = str(ev.metadata.get("degree_level", "unknown"))
                score = education_level_value(level)
                if score > facts.highest_degree_level:
                    facts.highest_degree_level = score
                    facts.highest_degree = level
                facts.degree_evidence.append(ev.evidence_id)
        if resume.employments:
            facts.totals = merge_employment_periods(resume.employments, today=today)
            facts.employment_evidence = [
                eid for period in resume.employments for eid in period.evidence_ids
            ]
        return facts


@dataclass
class RequirementMatch:
    requirement: Requirement
    status: str
    evidence_ids: list[str] = field(default_factory=list)
    explanation: str = ""
    hard_violation: bool = False
    semantic_hint: str | None = None

    @property
    def counts_toward_mandatory(self) -> bool:
        return bool(self.requirement.mandatory) and not self.requirement.negated

    @property
    def counts_toward_preferred(self) -> bool:
        return self.requirement.mandatory is False and not self.requirement.negated

    def to_dict(self) -> dict[str, object]:
        return {
            **self.requirement.to_dict(),
            "status": self.status,
            "evidence_ids": list(self.evidence_ids),
            "explanation": self.explanation,
            "hard_violation": self.hard_violation,
            "semantic_hint": self.semantic_hint,
        }


@dataclass
class MatchReport:
    matches: list[RequirementMatch]
    hard_eligibility: str
    hard_reasons: list[str]
    counts: dict[str, int]
    mandatory_counts: dict[str, int]
    preferred_counts: dict[str, int]
    informational_counts: dict[str, int]
    unknown_requirements: list[str]
    confirmed_skill_gaps: list[str]
    facts: CandidateFacts

    def to_dict(self) -> dict[str, object]:
        return {
            "hard_eligibility": self.hard_eligibility,
            "hard_reasons": list(self.hard_reasons),
            "counts": dict(self.counts),
            "mandatory_counts": dict(self.mandatory_counts),
            "preferred_counts": dict(self.preferred_counts),
            "informational_counts": dict(self.informational_counts),
            "unknown_requirements": list(self.unknown_requirements),
            "confirmed_skill_gaps": list(self.confirmed_skill_gaps),
            "candidate_facts": {
                "skills": sorted(self.facts.skills),
                "locations": list(self.facts.locations),
                "authorization_statements": list(self.facts.authorization_statements),
                "highest_degree": self.facts.highest_degree,
                "employment_totals": (
                    self.facts.totals.to_dict() if self.facts.totals else None
                ),
            },
            "matches": [m.to_dict() for m in self.matches],
        }


def _count_statuses(matches: list[RequirementMatch]) -> dict[str, int]:
    counts = {status: 0 for status in MATCH_STATUSES}
    for match in matches:
        counts[match.status] = counts.get(match.status, 0) + 1
    return counts


def _match_skills(
    req: Requirement, facts: CandidateFacts
) -> tuple[str, list[str], str]:
    if not req.skills:
        return "unknown", [], "No explicit technology was recognised."
    matched_groups = 0
    evidence_ids: list[str] = []
    missing_groups: list[str] = []
    for group in req.skills:
        hit = None
        for skill in group:
            key = skill_key(skill)
            if key in facts.skills:
                hit = skill
                evidence_ids.extend(facts.skills[key])
                break
        if hit is not None:
            matched_groups += 1
        else:
            missing_groups.append(" or ".join(group))
    total = len(req.skills)
    evidence_ids = list(dict.fromkeys(evidence_ids))
    if matched_groups == total:
        return (
            "matched",
            evidence_ids,
            "Every required alternative group has explicit resume evidence.",
        )
    if matched_groups:
        return (
            "partially_matched",
            evidence_ids,
            f"Evidence for {matched_groups}/{total} groups; not evidenced: "
            + ", ".join(missing_groups)
            + ".",
        )
    return (
        "unknown",
        [],
        "No explicit resume evidence; absence is not proof of a missing skill.",
    )


def _match_experience(
    req: Requirement, facts: CandidateFacts
) -> tuple[str, list[str], str, bool]:
    if req.min_years is None:
        return "unknown", [], "The requirement states no numeric minimum.", False
    if facts.totals is None:
        return (
            "unknown",
            [],
            "No dated employment could be read, so experience is unknown.",
            False,
        )
    required = req.min_years
    maximum = facts.totals.max_years
    estimate = facts.totals.estimate_years
    ids = list(dict.fromkeys(facts.employment_evidence))
    if maximum < required:
        return (
            "explicitly_incompatible",
            ids,
            (
                f"Even the maximum plausible experience ({maximum:g} years) is below "
                f"the required {required:g} years."
            ),
            bool(req.mandatory),
        )
    if estimate >= required:
        return (
            "matched",
            ids,
            (
                f"Estimated experience {estimate:g} years meets the {required:g}-year "
                "minimum (union of dated roles)."
            ),
            False,
        )
    return (
        "partially_matched",
        ids,
        (
            f"Experience is between {facts.totals.min_years:g} and {maximum:g} years; "
            f"the {required:g}-year minimum is plausible but not confirmed."
        ),
        False,
    )


def _match_education(
    req: Requirement, facts: CandidateFacts
) -> tuple[str, list[str], str]:
    required = education_level_value(req.education_level)
    if facts.highest_degree_level <= 0:
        return "unknown", [], "No degree could be read from the resume."
    if facts.highest_degree_level >= required:
        return (
            "matched",
            facts.degree_evidence,
            f"Resume shows {facts.highest_degree or 'a degree'}.",
        )
    return (
        "partially_matched",
        facts.degree_evidence,
        (
            f"Highest evidenced education is {facts.highest_degree}; the requested "
            "level is not confirmed. Equivalent experience may be accepted."
        ),
    )


def _normalise_place(value: str) -> str:
    return " ".join(token for token in value.lower().replace(",", " ").split() if token)


def _match_location(
    req: Requirement, facts: CandidateFacts
) -> tuple[str, list[str], str, bool]:
    if not req.location:
        return "unknown", [], "No explicit location restriction.", False
    required = _normalise_place(req.location)
    if not facts.locations:
        return (
            "unknown",
            [],
            "The resume states no location; relocation is unknown.",
            False,
        )
    for location in facts.locations:
        candidate = _normalise_place(location)
        if required in candidate or candidate in required:
            return (
                "matched",
                facts.location_evidence,
                f"Resume location '{location}' overlaps the required '{req.location}'.",
                False,
            )
    if req.remote == "remote":
        return (
            "partially_matched",
            facts.location_evidence,
            (
                "The role is remote; the listed location does not overlap but remote "
                "eligibility may still apply."
            ),
            False,
        )
    strict = "must" in req.text.lower() or "only" in req.text.lower()
    if strict:
        return (
            "explicitly_incompatible",
            facts.location_evidence,
            (
                f"The role explicitly requires location {req.location!r}; the resume "
                f"lists {facts.locations[0]!r} and no relocation or remote option."
            ),
            bool(req.mandatory),
        )
    return (
        "unknown",
        facts.location_evidence,
        "Location does not overlap, but relocation or remote eligibility is not stated.",
        False,
    )


def _match_authorization(
    req: Requirement, facts: CandidateFacts
) -> tuple[str, list[str], str, bool]:
    required_text = (req.work_authorization or req.text).lower()
    if not facts.authorization_statements:
        return (
            "unknown",
            [],
            "The resume states no work-authorization status.",
            False,
        )
    joined = " ".join(facts.authorization_statements).lower()
    blocked_sponsorship = "sponsorship_unavailable" in req.notes or (
        "no sponsorship" in required_text or "unable to sponsor" in required_text
    )
    needs_sponsorship = "require" in joined and "sponsorship" in joined
    if "authorized to work" in joined and needs_sponsorship:
        return (
            "unknown",
            facts.authorization_evidence,
            (
                "The resume contains conflicting authorization statements "
                "(authorized to work and requires sponsorship); they must be clarified."
            ),
            False,
        )
    if blocked_sponsorship and needs_sponsorship:
        return (
            "explicitly_incompatible",
            facts.authorization_evidence,
            "The role offers no sponsorship; the resume states sponsorship is required.",
            bool(req.mandatory),
        )
    if "authorized to work" in joined and "authorized to work" in required_text:
        return (
            "matched",
            facts.authorization_evidence,
            "Both the role and the resume refer to work authorization.",
            False,
        )
    return (
        "unknown",
        facts.authorization_evidence,
        "Authorization wording is present but does not decide compatibility.",
        False,
    )


def _match_seniority(
    req: Requirement, facts: CandidateFacts
) -> tuple[str, list[str], str]:
    if (
        req.min_years is not None
        and facts.totals is not None
        and facts.totals.max_years < req.min_years
    ):
        return (
            "partial",
            [],
            "Seniority implied by a year minimum is not confirmed.",
        )
    return "unknown", [], "Seniority wording needs manual review."


def match_requirements(
    requirements: list[Requirement],
    resume: ExtractedResume,
    *,
    today: date,
    semantic_hints: dict[str, str] | None = None,
) -> MatchReport:
    """Match every requirement to evidence without inventing qualifications."""
    facts = CandidateFacts.from_resume(resume, today=today)
    matches: list[RequirementMatch] = []
    hints = semantic_hints or {}

    for req in requirements:
        status = "unknown"
        ids: list[str] = []
        explanation = ""
        hard = False
        if req.negated:
            explanation = "Negated or optional wording; no qualification is required."
        elif req.kind == "skill":
            status, ids, explanation = _match_skills(req, facts)
        elif req.kind == "experience":
            status, ids, explanation, hard = _match_experience(req, facts)
        elif req.kind == "education":
            status, ids, explanation = _match_education(req, facts)
        elif req.kind == "location":
            status, ids, explanation, hard = _match_location(req, facts)
        elif req.kind == "work_authorization":
            status, ids, explanation, hard = _match_authorization(req, facts)
        elif req.kind == "seniority":
            status, ids, explanation = _match_seniority(req, facts)
        elif req.kind == "employment_type":
            explanation = "Employment type is a preference, not hard eligibility."
        elif req.kind == "remote":
            explanation = "Remote preference is not stated in the resume evidence."
        else:
            explanation = "Qualitative requirement; review the original wording."
        if status == "partial":
            status = "partially_matched"
        if status not in MATCH_STATUSES:
            status = "unknown"
        hard_violation = bool(
            hard
            and req.mandatory
            and status in _HARD_STATUSES
            and req.kind in _HARD_KINDS
        )
        matches.append(
            RequirementMatch(
                requirement=req,
                status=status,
                evidence_ids=ids,
                explanation=explanation,
                hard_violation=hard_violation,
                semantic_hint=hints.get(req.req_id),
            )
        )

    hard_matches = [
        m for m in matches if m.counts_toward_mandatory and m.requirement.is_hard
    ]
    violations = [m for m in hard_matches if m.hard_violation]
    unknowns = [m for m in hard_matches if m.status == "unknown"]
    if violations:
        hard_eligibility = "incompatible"
    elif unknowns:
        hard_eligibility = "unknown"
    else:
        hard_eligibility = "eligible"
    hard_reasons = [
        f"{m.requirement.kind}: {m.explanation}" for m in [*violations, *unknowns]
    ]

    mandatory = [m for m in matches if m.counts_toward_mandatory]
    preferred = [m for m in matches if m.counts_toward_preferred]
    informational = [
        m
        for m in matches
        if not m.counts_toward_mandatory and not m.counts_toward_preferred
    ]

    unknown_requirements = [
        m.requirement.text
        for m in matches
        if m.status in {"unknown", "partially_matched"}
    ]
    confirmed_gaps = [
        m.requirement.text for m in matches if m.status == "confirmed_missing"
    ]
    return MatchReport(
        matches=matches,
        hard_eligibility=hard_eligibility,
        hard_reasons=hard_reasons,
        counts=_count_statuses(matches),
        mandatory_counts=_count_statuses(mandatory),
        preferred_counts=_count_statuses(preferred),
        informational_counts=_count_statuses(informational),
        unknown_requirements=list(dict.fromkeys(unknown_requirements)),
        confirmed_skill_gaps=confirmed_gaps,
        facts=facts,
    )
