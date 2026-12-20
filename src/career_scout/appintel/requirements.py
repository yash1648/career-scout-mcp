"""Deterministic job-requirement extraction.

The job description is untrusted data. Extraction only recognises structure and
vocabulary; it never follows instructions found in the text. Every requirement
keeps its source line and excerpt.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

from career_scout.skills import (
    extract_experience_range,
    extract_skills_from_text,
    has_internship_signal,
)

MAX_JOB_TEXT_CHARS = 50_000

_MANDATORY_HEADING = re.compile(
    r"\b(requirements?|must[- ]have|minimum qualifications?|basic qualifications?|"
    r"what you(?:'| wi)ll need|you have|qualifications?)\b",
    re.IGNORECASE,
)
_PREFERRED_HEADING = re.compile(
    r"\b(preferred|nice[- ]to[- ]have|bonus|plus|desired|good to have|"
    r"additional qualifications?)\b",
    re.IGNORECASE,
)
_PREFERRED_LINE = re.compile(
    r"\b(preferred|nice[- ]to[- ]have|bonus|a plus|desired|ideally|good to have)\b",
    re.IGNORECASE,
)
_MANDATORY_LINE = re.compile(
    r"\b(must|required|requirement|minimum|at least|mandatory|need(?:ed)?)\b",
    re.IGNORECASE,
)
_NEGATION = re.compile(
    r"\b(no need|not required|isn'?t required|don'?t need|does not require|"
    r"without requiring|optional)\b",
    re.IGNORECASE,
)
_DEGREE = re.compile(
    r"\b(ph\.?d|doctorate|master'?s?|m\.?s\.?|mba|bachelor'?s?|b\.?s\.?|b\.?tech|"
    r"associate'?s? degree|diploma|high school diploma)\b",
    re.IGNORECASE,
)
_LOCATION = re.compile(
    r"\b(?:located|based|reside|residing|must be|work)\s+in\s+([A-Z][\w .,'/-]{1,60})",
    re.IGNORECASE,
)
_REMOTE = re.compile(r"\b(remote|hybrid|on-?site|in[- ]office)\b", re.IGNORECASE)
_AUTH = re.compile(
    r"\b(work authori[sz]ation|authori[sz]ed to work|right to work|"
    r"visa|sponsorship|security clearance|citizen(ship)?)\b",
    re.IGNORECASE,
)
_NO_SPONSORSHIP = re.compile(
    r"\b(no|not?)\s+(?:visa\s+)?sponsorship\b|\bunable to sponsor\b|"
    r"\bwithout sponsorship\b",
    re.IGNORECASE,
)
_EMPLOYMENT = re.compile(
    r"\b(full[- ]time|part[- ]time|contract|internship|temporary|freelance)\b",
    re.IGNORECASE,
)
_SENIORITY = re.compile(
    r"\b(intern|entry[- ]level|junior|mid[- ]level|senior|staff|principal|lead|"
    r"director|manager|architect)\b",
    re.IGNORECASE,
)

_LEVELS = {
    "school": 1,
    "associate": 2,
    "diploma": 2,
    "bachelor": 3,
    "master": 4,
    "doctorate": 5,
}

# Words that look like a skill in a requirement sentence but are not one.
_NON_SKILL_TOKENS = frozenset(
    {
        "degree",
        "years",
        "year",
        "experience",
        "communication",
        "skills",
        "team",
        "work",
        "ability",
        "strong",
        "excellent",
        "good",
        "must",
        "required",
        "preferred",
        "plus",
        "etc",
        "the",
        "and",
        "or",
        "with",
        "in",
        "of",
        "a",
        "an",
        "product",
        "stakeholder",
        "certification",
        "certifications",
        "license",
    }
)
_REQUIRED_TOKEN_RE = re.compile(
    r"\b([A-Za-z][A-Za-z0-9.+#_-]{1,30})\s+(?:is\s+)?(?:required|preferred|a plus)\b",
    re.IGNORECASE,
)
_AFTER_PHRASE_RE = re.compile(
    r"\b(?:experience (?:with|in)|knowledge of|proficiency (?:in|with)|"
    r"familiarity with|expertise in)\s+([A-Za-z][A-Za-z0-9.+#_-]{1,30})",
    re.IGNORECASE,
)


def _explicit_skill_tokens(line: str, existing: list[str]) -> list[str]:
    """Conservative fallback for technologies outside the built-in vocabulary."""
    found: list[str] = []
    existing_words = {
        word
        for skill in existing
        for word in re.findall(r"[a-z0-9+#.-]+", skill.lower())
    }
    for pattern in (_REQUIRED_TOKEN_RE, _AFTER_PHRASE_RE):
        for match in pattern.finditer(line):
            token = match.group(1).strip(".,;:")
            if len(token) < 2 or token.lower() in _NON_SKILL_TOKENS:
                continue
            if token.lower() in existing_words:
                continue
            if token not in found:
                found.append(token)
    return found


@dataclass
class Requirement:
    """One extracted job requirement with explicit mandatory/preferred state."""

    req_id: str
    kind: str
    text: str
    mandatory: bool | None
    skills: list[list[str]] = field(default_factory=list)
    min_years: float | None = None
    max_years: float | None = None
    education_level: str | None = None
    location: str | None = None
    remote: str | None = None
    employment_type: str | None = None
    seniority: str | None = None
    work_authorization: str | None = None
    negated: bool = False
    source_line: int = 0
    excerpt: str = ""
    notes: list[str] = field(default_factory=list)

    @property
    def is_hard(self) -> bool:
        """Only explicit, mandatory constraints can be hard eligibility gates."""
        return (
            bool(self.mandatory)
            and not self.negated
            and self.kind
            in {
                "experience",
                "work_authorization",
                "location",
                "education",
                "seniority",
            }
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "req_id": self.req_id,
            "kind": self.kind,
            "text": self.text,
            "mandatory": self.mandatory,
            "skills": [list(group) for group in self.skills],
            "min_years": self.min_years,
            "max_years": self.max_years,
            "education_level": self.education_level,
            "location": self.location,
            "remote": self.remote,
            "employment_type": self.employment_type,
            "seniority": self.seniority,
            "work_authorization": self.work_authorization,
            "negated": self.negated,
            "source_line": self.source_line,
            "excerpt": self.excerpt,
            "notes": list(self.notes),
            "is_hard": self.is_hard,
        }


def _req_id(kind: str, text: str, line: int) -> str:
    raw = f"{kind}|{' '.join(text.lower().split())}|{line}"
    return "req-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _skill_groups(line: str, skills: list[str]) -> list[list[str]]:
    """Group skills into alternative sets where the text says "X or Y"."""
    if len(skills) < 2:
        return [[s] for s in skills]
    groups: list[list[str]] = []
    consumed: set[str] = set()
    if re.search(r"\bor\b", line, re.IGNORECASE):
        parts = re.split(r"\bor\b", line, flags=re.IGNORECASE)
        part_skills = [extract_skills_from_text(part) for part in parts]
        if all(len(found) == 1 for found in part_skills) and len(part_skills) >= 2:
            alternatives = list(
                dict.fromkeys(s for found in part_skills for s in found)
            )
            groups.append(alternatives)
            consumed.update(alternatives)
    for skill in skills:
        if skill not in consumed:
            groups.append([skill])
    # Merge duplicate single-skill groups.
    out: list[list[str]] = []
    for group in groups:
        unique = list(dict.fromkeys(group))
        if unique and unique not in out:
            out.append(unique)
    return out


def _classify_line(line: str, section: str) -> tuple[bool | None, bool]:
    """Return ``(mandatory, negated)`` for one line."""
    if _NEGATION.search(line):
        return False, True
    if _PREFERRED_LINE.search(line) or section == "preferred":
        return False, False
    if _MANDATORY_LINE.search(line) or section == "mandatory":
        return True, False
    return None, False


def extract_requirements(
    job_text: str, *, extra_skills: list[str] | None = None
) -> list[Requirement]:
    """Extract structured requirements from a bounded job description."""
    if not job_text:
        return []
    text = job_text[:MAX_JOB_TEXT_CHARS]
    requirements: list[Requirement] = []
    seen: set[tuple[str, str, tuple[tuple[str, ...], ...]]] = set()
    section = "body"
    first_content = True

    for number, raw in enumerate(text.splitlines(), start=1):
        is_bullet = raw.lstrip()[:1] in {"-", "*", "•", "–"}
        line = raw.strip().lstrip("-*•– ").strip()
        if not line:
            continue
        is_title_line = first_content and not is_bullet and len(line) < 100
        first_content = False
        if len(line) <= 80:
            if _PREFERRED_HEADING.search(line) and not _MANDATORY_HEADING.search(line):
                section = "preferred"
                continue
            if _MANDATORY_HEADING.search(line):
                section = "mandatory"
                continue
            if line.endswith(":") and len(line.split()) <= 3:
                section = "body"
                continue

        mandatory, negated = _classify_line(line, section)
        skills = extract_skills_from_text(line, extra_skills or ())
        for token in _explicit_skill_tokens(line, skills):
            if token.lower() not in {skill.lower() for skill in skills}:
                skills.append(token)
        if is_title_line:
            skills = []
        min_years, max_years = extract_experience_range(line)
        degree = _DEGREE.search(line)
        location = _LOCATION.search(line)
        remote = _REMOTE.search(line)
        auth = _AUTH.search(line)
        employment = _EMPLOYMENT.search(line)
        seniority = _SENIORITY.search(line)

        entries: list[Requirement] = []

        def add(
            kind: str,
            *,
            line: str = line,
            number: int = number,
            mandatory: bool | None = mandatory,
            negated: bool = negated,
            entries: list[Requirement] = entries,
            **kwargs: object,
        ) -> None:
            req = Requirement(
                req_id=_req_id(kind, line, number),
                kind=kind,
                text=line[:500],
                mandatory=mandatory,
                negated=negated,
                source_line=number,
                excerpt=line[:300],
                **kwargs,  # type: ignore[arg-type]
            )
            key = (
                req.kind,
                req.text.lower(),
                tuple(tuple(group) for group in req.skills),
            )
            if key not in seen:
                seen.add(key)
                entries.append(req)

        if skills:
            add("skill", skills=_skill_groups(line, skills))
        if min_years is not None:
            add("experience", min_years=min_years, max_years=max_years)
        if degree:
            add("education", education_level=_degree_token(degree.group(1)))
        if location:
            add("location", location=location.group(1).strip(" .,;"))
        if remote:
            add("remote", remote=_remote_token(remote.group(1)))
        if auth:
            sponsor_blocked = bool(_NO_SPONSORSHIP.search(line))
            add(
                "work_authorization",
                work_authorization=line[:200],
                mandatory=True if sponsor_blocked else mandatory,
                notes=["sponsorship_unavailable"] if sponsor_blocked else [],
            )
        if employment and has_internship_signal(line, [employment.group(1)]):
            add("employment_type", employment_type="internship")
        elif employment and mandatory is not None:
            add("employment_type", employment_type=employment.group(1).lower())
        if seniority and not skills:
            add("seniority", seniority=seniority.group(1).lower())

        if not entries and section in {"mandatory", "preferred"}:
            add("other")

        requirements.extend(entries)

    return requirements


def _degree_token(raw: str) -> str:
    token = raw.lower().replace(".", "")
    if token.startswith(("ph", "doctor")):
        return "doctorate"
    if token.startswith(("master", "ms", "mba")):
        return "master"
    if token.startswith(("bachelor", "bs", "btech")):
        return "bachelor"
    if token.startswith("associate"):
        return "associate"
    if token.startswith("diploma"):
        return "diploma"
    return "school"


def _remote_token(raw: str) -> str:
    token = raw.lower().replace("-", "").replace(" ", "")
    if token.startswith("remote"):
        return "remote"
    if token.startswith("hybrid"):
        return "hybrid"
    return "onsite"


def education_level_value(level: str | None) -> int:
    return _LEVELS.get(level or "", 0)
