"""Normalized skill taxonomy, strict boundary matching, and deterministic JD parsing."""

from __future__ import annotations

import re
from collections.abc import Iterable

SKILL_ALIASES: dict[str, str] = {
    "py": "python",
    "python3": "python",
    "js": "javascript",
    "ecmascript": "javascript",
    "ts": "typescript",
    "reactjs": "react",
    "react.js": "react",
    "nextjs": "next.js",
    "nodejs": "node.js",
    "springboot": "spring boot",
    "spring-boot": "spring boot",
    "k8s": "kubernetes",
    "postgres": "postgresql",
    "psql": "postgresql",
    "gh actions": "github actions",
    "github-actions": "github actions",
    "golang": "go",
    "csharp": "c#",
    "c-sharp": "c#",
    "cpp": "c++",
    "dotnet": ".net",
    "asp.net": ".net",
    "tf": "terraform",
    "aws": "aws",
    "amazon web services": "aws",
    "gcp": "gcp",
    "google cloud": "gcp",
    "google cloud platform": "gcp",
    "ci/cd": "ci/cd",
    "cicd": "ci/cd",
}

CANONICAL_SKILLS: tuple[str, ...] = (
    "python",
    "java",
    "javascript",
    "typescript",
    "go",
    "rust",
    "c",
    "c++",
    "c#",
    ".net",
    "r",
    "sql",
    "postgresql",
    "mysql",
    "mongodb",
    "redis",
    "kafka",
    "fastapi",
    "django",
    "flask",
    "spring boot",
    "react",
    "next.js",
    "node.js",
    "docker",
    "kubernetes",
    "terraform",
    "aws",
    "gcp",
    "azure",
    "linux",
    "git",
    "github actions",
    "ci/cd",
    "graphql",
    "rest",
)

_WS_RE = re.compile(r"\s+")
_EXP_RANGE_RE = re.compile(
    r"\b(\d+(?:\.\d+)?)\s*(?:-|to|–)\s*(\d+(?:\.\d+)?)\s*(?:\+?\s*)?(?:years?|yrs?)\b",
    re.IGNORECASE,
)
_EXP_PLUS_RE = re.compile(
    r"\b(?:min(?:imum)?\s+)?(\d+(?:\.\d+)?)\s*\+\s*(?:years?|yrs?)\b"
    r"|\b(?:at\s+least|minimum\s+of?)\s+(\d+(?:\.\d+)?)\s*(?:years?|yrs?)\b",
    re.IGNORECASE,
)
_FRESHER_RE = re.compile(
    r"\b(?:fresher|freshers|new\s+grad(?:uate)?|entry[\s-]level)\b",
    re.IGNORECASE,
)
_PREFERRED_LINE_RE = re.compile(
    r"\b(?:nice\s+to\s+have|preferred|bonus|plus|good\s+to\s+have|optional)\b",
    re.IGNORECASE,
)


def canonicalize_skill(raw: str) -> str:
    """Normalize a skill string to its canonical lowercase taxonomy key."""
    cleaned = _WS_RE.sub(" ", raw.strip().lower())
    return SKILL_ALIASES.get(cleaned, cleaned)


def _boundary_pattern(term: str) -> re.Pattern[str]:
    """Build a strict boundary regex so short/punctuated tokens never cross-match."""
    return re.compile(
        rf"(?<![A-Za-z0-9_+#.]){re.escape(term)}(?![A-Za-z0-9_+#.])",
        re.IGNORECASE,
    )


_TERM_PATTERNS: dict[str, re.Pattern[str]] = {
    term: _boundary_pattern(term) for term in {*CANONICAL_SKILLS, *SKILL_ALIASES.keys()}
}


def skill_present_in_text(text: str, skill: str) -> bool:
    """True when ``skill`` (or any of its aliases) appears with strict word boundaries."""
    if not text:
        return False
    canon = canonicalize_skill(skill)
    candidates = [
        canon,
        *(alias for alias, target in SKILL_ALIASES.items() if target == canon),
    ]
    for candidate in candidates:
        pat = _TERM_PATTERNS.get(candidate) or _boundary_pattern(candidate)
        if pat.search(text):
            return True
    return False


def extract_skills_from_text(text: str, extra_skills: Iterable[str] = ()) -> list[str]:
    """Deterministically extract canonical skills from text using strict boundaries."""
    if not text:
        return []
    vocab = list(
        dict.fromkeys(
            [*CANONICAL_SKILLS, *(canonicalize_skill(s) for s in extra_skills if s)]
        )
    )
    found: list[str] = []
    for skill in vocab:
        if skill_present_in_text(text, skill):
            found.append(skill)
    return found


def extract_experience_range(text: str) -> tuple[float | None, float | None]:
    """Deterministically extract (min_years, max_years) from JD text."""
    if not text:
        return None, None
    if m := _EXP_RANGE_RE.search(text):
        lo, hi = float(m.group(1)), float(m.group(2))
        return (min(lo, hi), max(lo, hi))
    if m := _EXP_PLUS_RE.search(text):
        val = float(m.group(1) or m.group(2))
        return (val, None)
    if _FRESHER_RE.search(text):
        return (0.0, 1.0)
    return None, None


def categorize_jd_skills(
    text: str, extra_skills: Iterable[str] = ()
) -> tuple[list[str], list[str]]:
    """Split extracted JD skills into ``(required_skills, preferred_skills)``."""
    if not text:
        return [], []
    required: list[str] = []
    preferred: list[str] = []
    in_preferred_section = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        is_pref_line = bool(_PREFERRED_LINE_RE.search(line))
        if is_pref_line and len(line) < 60 and ":" in line:
            in_preferred_section = True
        skills = extract_skills_from_text(line, extra_skills=extra_skills)
        target = preferred if (is_pref_line or in_preferred_section) else required
        for s in skills:
            if s not in target:
                target.append(s)
    # Remove any skill from preferred if already in required
    req_set = set(required)
    preferred = [s for s in preferred if s not in req_set]
    return required, preferred
