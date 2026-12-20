"""Normalized skill taxonomy, strict boundary matching, and deterministic JD parsing."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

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


@lru_cache(maxsize=512)
def _boundary_pattern(term: str) -> re.Pattern[str]:
    """Build and cache a strict boundary regex so short/punctuated tokens never cross-match."""
    return re.compile(
        rf"(?<![A-Za-z0-9_+#.]){re.escape(term)}(?![A-Za-z0-9_+#]|\.[A-Za-z0-9_])",
        re.IGNORECASE,
    )


_TERM_PATTERNS: dict[str, re.Pattern[str]] = {
    term: _boundary_pattern(term) for term in {*CANONICAL_SKILLS, *SKILL_ALIASES.keys()}
}

_GO_PROSE_BLOCK_RE = re.compile(
    r"\bgo(?:\s+to|\s+live|\s+through|\s+ahead|\s+for|\s+with|\s+beyond|\s+above|\s+deep|\s+fast|\s+far|-to-market|-live)\b"
    r"|\b(?:on\s+the|way\s+to)\s+go\b",
    re.IGNORECASE,
)
_GO_TECH_CONTEXT_RE = re.compile(
    r"(?:\bgolang\b|"
    r"(?i:\b(?:in|with|using|experience\s+(?:in|with)|proficiency\s+in)\s+go\b)|"
    r"(?i:\bgo\s+(?:developer|engineer|programming|language|lang|services|microservices|backend)\b)|"
    r"(?<![A-Za-z0-9_+#.])Go(?![A-Za-z0-9_+#.])(?=\s*[,/)])|"
    r"\(\s*Go\s*\))",
)
_C_TECH_CONTEXT_RE = re.compile(
    r"(?:(?i:\b(?:embedded|ansi)\s+c\b)|"
    r"(?i:\bc\s+(?:programming|language|developer|engineer|compiler)\b)|"
    r"(?i:\b(?:in|with|using)\s+)C(?![A-Za-z0-9_+#.])|"
    r"(?<![A-Za-z0-9_+#.])C\s*/\s*C\+\+|"
    r"C\+\+\s*/\s*C(?![A-Za-z0-9_+#.])|"
    r"(?<![A-Za-z0-9_+#.])C\s*,\s*(?:C\+\+|Python|Java|Go|Rust)\b)",
)
_R_TECH_CONTEXT_RE = re.compile(
    r"(?:(?i:\b(?:r\s+programming|r\s+language|rstudio)\b)|"
    r"(?i:\b(?:in|with|using)\s+)R(?![A-Za-z0-9_+#.])|"
    r"(?<![A-Za-z0-9_+#.])R\s*[/,]\s*(?:Python|SQL|SAS)\b|"
    r"\b(?:Python|SQL|SAS)\s*[/,]\s*R(?![A-Za-z0-9_+#.]))",
)


_ALIASES_BY_SKILL = {
    skill: tuple(alias for alias, target in SKILL_ALIASES.items() if target == skill)
    for skill in set(SKILL_ALIASES.values())
}


def skill_present_in_text(
    text: str, skill: str, *, _ascii_lower: str | None = None
) -> bool:
    """True when ``skill`` (or any of its aliases) appears with strict word boundaries."""
    if not text:
        return False
    canon = canonicalize_skill(skill)
    if canon == "go":
        cleaned = _GO_PROSE_BLOCK_RE.sub(" ", text)
        return bool(_GO_TECH_CONTEXT_RE.search(cleaned))
    if canon == "c":
        return bool(_C_TECH_CONTEXT_RE.search(text))
    if canon == "r":
        return bool(_R_TECH_CONTEXT_RE.search(text))

    for candidate in (canon, *_ALIASES_BY_SKILL.get(canon, ())):
        if (
            _ascii_lower is not None
            and candidate.isascii()
            and candidate not in _ascii_lower
        ):
            continue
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
    # For ASCII inputs a literal miss also rules out the boundary regex.
    # Unicode uses the regex directly to preserve its case-insensitive behavior.
    ascii_lower = text.lower() if text.isascii() else None
    found: list[str] = []
    for skill in vocab:
        if skill_present_in_text(text, skill, _ascii_lower=ascii_lower):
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


# --------------------------------------------------------------------------------------
# Unified Query Intent & Matching Engine
# --------------------------------------------------------------------------------------

_ROLE_SYNONYM_FAMILIES: tuple[tuple[str, ...], ...] = (
    (
        "software engineer",
        "software engineering",
        "software developer",
        "software development",
        "sde",
        "sde i",
        "sde 1",
        "swe",
    ),
    (
        "backend engineer",
        "backend developer",
        "back-end engineer",
        "back-end developer",
        "server-side engineer",
    ),
    (
        "frontend engineer",
        "frontend developer",
        "front-end engineer",
        "front-end developer",
    ),
    (
        "full stack engineer",
        "full stack developer",
        "full-stack engineer",
        "full-stack developer",
        "fullstack engineer",
        "fullstack developer",
    ),
    (
        "graduate engineer",
        "graduate engineer trainee",
        "associate software engineer",
        "associate engineer",
        "entry-level engineer",
        "entry level engineer",
        "junior software engineer",
        "junior developer",
        "junior backend developer",
    ),
    (
        "devops engineer",
        "site reliability engineer",
        "sre",
        "platform engineer",
        "cloud engineer",
    ),
    (
        "machine learning engineer",
        "ml engineer",
        "ai engineer",
    ),
    (
        "data analyst",
        "business intelligence analyst",
        "bi analyst",
    ),
    (
        "software engineering intern",
        "software engineer intern",
        "software engineering internship",
        "software developer intern",
        "software development intern",
        "software intern",
        "sde intern",
        "swe intern",
        "backend engineering intern",
        "backend intern",
        "frontend engineering intern",
        "frontend intern",
        "full stack intern",
        "full-stack intern",
        "fullstack intern",
        "software engineering co-op",
    ),
)

_SENIORITY_GROUPS: dict[str, tuple[str, ...]] = {
    "intern": ("intern", "internship", "co-op", "coop", "trainee"),
    "junior": (
        "junior",
        "jr",
        "entry-level",
        "entry level",
        "associate",
        "graduate",
        "fresher",
    ),
    "mid": ("mid-level", "mid level", "intermediate"),
    "senior": ("senior", "sr", "sr."),
    "staff": ("staff",),
    "principal": ("principal", "distinguished"),
    "lead": ("lead", "tech lead", "team lead"),
    "manager": ("manager", "engineering manager"),
    "director": ("director", "vp", "vice president", "rvp", "head of"),
}

_INTERN_INCOMPATIBLE_TITLES_RE = re.compile(
    r"\b(?:senior|sr\.?|staff|principal|lead|manager|director|head\s+of|vice\s+president|vp|rvp|svp|evp|chief|executive|account\s+executive)\b",
    re.IGNORECASE,
)
_JUNIOR_INCOMPATIBLE_TITLES_RE = re.compile(
    r"\b(?:senior|sr\.?|staff|principal|director|head\s+of|vice\s+president|vp|rvp|svp|evp|chief)\b",
    re.IGNORECASE,
)
_NON_TECH_ROLE_TITLES_RE = re.compile(
    r"\b(?:account\s+executive|sales\s+(?:lead|representative|ops|manager)|business\s+developer|customer\s+support)\b",
    re.IGNORECASE,
)
_QUERY_GENERIC_WORDS = frozenset(
    {
        "and",
        "the",
        "for",
        "with",
        "in",
        "at",
        "of",
        "to",
        "or",
        "a",
        "an",
        "remote",
        "job",
        "jobs",
        "role",
        "position",
        "developer",
        "engineer",
        "engineering",
        "software",
    }
)
_KNOWN_SKILLS_SET = frozenset({*CANONICAL_SKILLS, *SKILL_ALIASES.keys()})


@dataclass(frozen=True, slots=True)
class QueryIntent:
    raw_query: str
    required_terms: tuple[str, ...]
    excluded_terms: tuple[str, ...]
    skills: tuple[str, ...]
    role_phrases: tuple[str, ...]
    seniority: str | None
    is_intern: bool
    other_terms: tuple[str, ...]


_QUERY_CLAUSE_RE = re.compile(r'([+-]?)(?:"([^"]+)"|([^\s]+))')


def parse_query_intent(query: str) -> QueryIntent:
    """Decompose a raw search query into skills, role synonyms, seniority, and +/- clauses."""
    required: list[str] = []
    excluded: list[str] = []
    free_parts: list[str] = []

    for sign, quoted, bare in _QUERY_CLAUSE_RE.findall(query.strip()):
        term = (quoted or bare).strip()
        if not term:
            continue
        if sign == "-":
            excluded.append(term)
        elif sign == "+" or quoted:
            required.append(term)
        else:
            free_parts.append(term)

    free_text = " ".join(free_parts)
    low_free = free_text.lower()

    # Detect seniority
    seniority: str | None = None
    is_intern = False
    for group, markers in _SENIORITY_GROUPS.items():
        if any(_boundary_pattern(m).search(low_free) for m in markers):
            seniority = group
            if group == "intern":
                is_intern = True
            break

    # Detect role synonym family
    role_phrases: list[str] = []
    for fam in _ROLE_SYNONYM_FAMILIES:
        if any(_boundary_pattern(phrase).search(low_free) for phrase in fam):
            role_phrases.extend(fam)

    # Detect skills in free query
    skills: list[str] = []
    for tok in free_parts:
        low_tok = tok.lower().strip(",/")
        if low_tok in _KNOWN_SKILLS_SET:
            canon = canonicalize_skill(low_tok)
            if canon not in skills:
                skills.append(canon)
    for m_skill in CANONICAL_SKILLS:
        if (
            " " in m_skill
            and m_skill not in skills
            and _boundary_pattern(m_skill).search(low_free)
        ):
            skills.append(m_skill)

    # Remaining meaningful terms (not skills, not generic role scaffolding, not seniority)
    sen_markers = {m for ms in _SENIORITY_GROUPS.values() for m in ms}
    other_terms: list[str] = []
    for tok in free_parts:
        low_tok = tok.lower().strip(",/")
        if (
            low_tok in _KNOWN_SKILLS_SET
            or low_tok in _QUERY_GENERIC_WORDS
            or low_tok in sen_markers
            or len(low_tok) < 2
        ):
            continue
        if low_tok not in other_terms:
            other_terms.append(low_tok)

    return QueryIntent(
        raw_query=query,
        required_terms=tuple(dict.fromkeys(required)),
        excluded_terms=tuple(dict.fromkeys(excluded)),
        skills=tuple(skills),
        role_phrases=tuple(dict.fromkeys(role_phrases)),
        seniority=seniority,
        is_intern=is_intern,
        other_terms=tuple(other_terms),
    )


def _job_fields_for_match(
    job: Any,
) -> tuple[str, str, list[str], list[str], list[str]]:
    if isinstance(job, Mapping):
        title = str(job.get("title") or "")
        desc = str(job.get("description") or "")
        tags = [str(x) for x in (job.get("tags") or [])]
        hints = [str(x) for x in (job.get("skill_hints") or [])]
        emp_types = [str(x) for x in (job.get("employment_types") or [])]
        return title, desc, tags, hints, emp_types
    return (
        str(getattr(job, "title", "") or ""),
        str(getattr(job, "description", "") or ""),
        [str(x) for x in (getattr(job, "tags", None) or [])],
        [str(x) for x in (getattr(job, "skill_hints", None) or [])],
        [str(x) for x in (getattr(job, "employment_types", None) or [])],
    )


def _term_in_text_or_tags(
    term: str, full_text: str, structured_skills: set[str]
) -> bool:
    low = term.lower().strip()
    if low in _KNOWN_SKILLS_SET:
        canon = canonicalize_skill(low)
        if canon in structured_skills:
            return True
        return skill_present_in_text(full_text, canon)
    return bool(_boundary_pattern(term).search(full_text))


def has_internship_signal(title: str, employment_types: Iterable[str]) -> bool:
    return any(
        _boundary_pattern(marker).search(value)
        for marker in _SENIORITY_GROUPS["intern"]
        for value in (title, *employment_types)
    )


_SOFTWARE_EVIDENCE_RE = re.compile(
    r"\b(?:software\s+(?:engineer|engineering|developer|development)|programming|coding|sdk|api|rest\s+api|microservices|backend|frontend|full[\s-]?stack)\b",
    re.IGNORECASE,
)
_NO_CODING_NEGATION_RE = re.compile(
    r"\b(?:no\s+programming|no\s+coding|no\s+software\s+development|non[\s-]technical)\b",
    re.IGNORECASE,
)
_NON_SOFTWARE_ENG_RE = re.compile(
    r"\b(?:mechanical|civil|electrical|power\s+grid|chemical|hvac|solidworks|autocad|transformer\s+layout|load[\s-]flow)\b",
    re.IGNORECASE,
)


def match_query_to_job(intent: QueryIntent, job: Any) -> bool:
    """Evaluate whether a job satisfies a parsed ``QueryIntent``."""
    title, desc, tags, hints, emp_types = _job_fields_for_match(job)
    full_text = "\n".join(
        part for part in (title, desc, " ".join(tags), " ".join(hints)) if part
    )
    structured_skills = {canonicalize_skill(t) for t in (*tags, *hints) if t}

    # 1. Explicit exclusions (-term)
    for exc in intent.excluded_terms:
        if _term_in_text_or_tags(exc, full_text, structured_skills):
            return False

    # 2. Explicit required terms (+term or "quoted")
    for req in intent.required_terms:
        if not _term_in_text_or_tags(req, full_text, structured_skills):
            return False

    # 3. Intern / Seniority intent
    if intent.is_intern:
        if _INTERN_INCOMPATIBLE_TITLES_RE.search(
            title
        ) or _NON_TECH_ROLE_TITLES_RE.search(title):
            return False
        if not has_internship_signal(title, emp_types):
            return False
        if _NO_CODING_NEGATION_RE.search(full_text):
            return False
        if _NON_SOFTWARE_ENG_RE.search(full_text) and not extract_skills_from_text(
            full_text
        ):
            return False
    elif intent.seniority == "junior":
        if _JUNIOR_INCOMPATIBLE_TITLES_RE.search(
            title
        ) or _NON_TECH_ROLE_TITLES_RE.search(title):
            return False
    elif intent.seniority in (
        "senior",
        "staff",
        "principal",
        "lead",
        "manager",
        "director",
    ):
        markers = _SENIORITY_GROUPS[intent.seniority]
        if not any(_boundary_pattern(m).search(title) for m in markers):
            return False

    # 4. Skills in query (all queried skills must match via strict boundary or tags)
    for sk in intent.skills:
        if sk not in structured_skills and not skill_present_in_text(full_text, sk):
            return False

    # 5. Role / other terms
    if intent.role_phrases:
        # Check title against role synonym family, OR if skills already matched, allow tech-role title
        title_role_hit = any(
            _boundary_pattern(p).search(title) for p in intent.role_phrases
        )
        if not title_role_hit and intent.is_intern:
            # For software internship queries, also accept software/backend/frontend/full-stack
            # roles or generic intern titles backed by clear software/programming evidence.
            software_title = re.search(
                r"\b(?:software|backend|back-end|frontend|front-end|full[\s-]?stack|fullstack|developer|programmer|sde|swe)\b",
                title,
                re.IGNORECASE,
            )
            if (
                software_title
                or extract_skills_from_text(full_text)
                or (
                    _SOFTWARE_EVIDENCE_RE.search(full_text)
                    and _SOFTWARE_EVIDENCE_RE.search(desc)
                )
            ):
                title_role_hit = True
        if not title_role_hit:
            # If user searched "Python Developer", don't match "Business Developer"
            if _NON_TECH_ROLE_TITLES_RE.search(title):
                return False
            # Allow if skills matched AND title has a technical role word (engineer/developer/programmer/architect/sde/swe)
            if intent.skills and re.search(
                r"\b(?:engineer|developer|programmer|architect|sde|swe|analyst|scientist|devops|sre)\b",
                title,
                re.IGNORECASE,
            ):
                pass
            elif not intent.skills:
                return False
    elif intent.other_terms and not all(
        _boundary_pattern(t).search(full_text) for t in intent.other_terms
    ):
        return False

    # If the query had only generic words like "Developer" with no skills/role_phrases/other_terms
    if (
        not intent.skills
        and not intent.role_phrases
        and not intent.other_terms
        and not intent.required_terms
        and not intent.is_intern
        and intent.seniority is None
    ):
        raw_clean = intent.raw_query.strip()
        if (
            raw_clean
            and not intent.excluded_terms
            and not _boundary_pattern(raw_clean).search(full_text)
        ):
            return False

    return True


def filter_jobs_by_query_structured(jobs: list[Any], query: str) -> list[Any]:
    """Filter jobs using boundary-aware, intent-preserving query matching."""
    if not query or not query.strip():
        return list(jobs)
    intent = parse_query_intent(query)
    return [job for job in jobs if match_query_to_job(intent, job)]


def filter_jobs_with_relaxation(
    jobs: list[Any], query: str, *, min_strict: int = 5
) -> tuple[list[Any], list[Any]]:
    """Return ``(strict_matches, relaxed_matches)`` without dropping explicit exclusions or seniority caps."""
    strict = filter_jobs_by_query_structured(jobs, query)
    if len(strict) >= min_strict:
        return strict, []
    intent = parse_query_intent(query)
    # Relaxed keeps excluded_terms, required_terms, and seniority/intern guards, relaxing role_phrases
    relaxed_intent = QueryIntent(
        raw_query=intent.raw_query,
        required_terms=intent.required_terms,
        excluded_terms=intent.excluded_terms,
        skills=intent.skills,
        role_phrases=(),
        seniority=intent.seniority,
        is_intern=intent.is_intern,
        other_terms=intent.other_terms,
    )
    strict_ids = {id(j) for j in strict}
    relaxed = [
        j
        for j in jobs
        if id(j) not in strict_ids and match_query_to_job(relaxed_intent, j)
    ]
    return strict, relaxed


SKILL_FEATURE_VERSION = (
    "v1:"
    + hashlib.sha256(
        json.dumps(sorted(SKILL_ALIASES.items()), separators=(",", ":")).encode()
    ).hexdigest()[:12]
)


def compute_skill_content_digest(job: Any) -> str:
    """Compute a deterministic digest of fields used for skill feature extraction."""
    if isinstance(job, Mapping):
        title = str(job.get("title") or "")
        tags = sorted(str(t) for t in (job.get("tags") or []))
        desc = str(job.get("description") or "")
    else:
        title = str(getattr(job, "title", "") or "")
        tags = sorted(str(t) for t in (getattr(job, "tags", None) or []))
        desc = str(getattr(job, "description", "") or "")
    blob = f"{title}\x00{','.join(tags)}\x00{desc}"
    return hashlib.sha256(blob.encode()).hexdigest()[:24]


@lru_cache(maxsize=256)
def _cached_description_skills(text: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    required, preferred = categorize_jd_skills(text)
    return tuple(required), tuple(preferred)


def extract_job_skill_features(
    job: Any, *, digest: str | None = None
) -> tuple[str, list[str], list[str], list[str]]:
    """Extract ``(content_digest, all_skills, required_skills, preferred_skills)`` canonically."""
    if isinstance(job, Mapping):
        title = str(job.get("title") or "")
        tags = job.get("tags") or []
        desc = str(job.get("description") or "")
    else:
        title = str(getattr(job, "title", "") or "")
        tags = getattr(job, "tags", None) or []
        desc = str(getattr(job, "description", "") or "")

    found: set[str] = set()
    for t in tags:
        c = canonicalize_skill(str(t))
        if c:
            found.add(c)
    text = " ".join(p for p in (title, desc) if p)
    if text:
        for s in extract_skills_from_text(text):
            c = canonicalize_skill(s)
            if c:
                found.add(c)

    req_set: set[str] = set()
    pref_set: set[str] = set()
    if desc and desc.strip():
        req_list, pref_list = (
            _cached_description_skills(desc)
            if len(desc) <= 4096
            else categorize_jd_skills(desc)
        )
        for s in req_list:
            c = canonicalize_skill(s)
            if c:
                req_set.add(c)
        for s in pref_list:
            c = canonicalize_skill(s)
            if c:
                pref_set.add(c)

    return (
        digest or compute_skill_content_digest(job),
        sorted(found),
        sorted(req_set),
        sorted(pref_set),
    )
