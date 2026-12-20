"""Pure, deterministic fit scoring — resume profile vs. job postings.

Every function here is side-effect free: same ``(profile, job, now)`` tuple in, same
``FitScore`` out. ``now`` is always injected (never read from the clock), so a re-run on
the same inputs reproduces the same shortlist byte for byte — including the envelope's
``generated_at``, which is set from the injected ``now``.

Two rules in this module exist because docs/PORTAL-RECON.md proved the naive version
wrong:

* The experience band is parsed from the job **body** text, never the title. Josh
  Software Pune titled a role "Backend Developer Java (Microservices)" that read like a
  junior opening while the body said "4 - 5 Years"; NTT Data said "5-8 years"; Zensar
  said "0-3 years". ``extract_experience_band`` never touches ``job.title``.
* An undated posting (``posted_at is None``) gets ``recency_score=None`` — it contributes
  zero recency credit and always sorts below any dated posting at an equal score, so it
  can never present as "latest" (``FitScore`` rejects ``recency_score > 0`` when undated).

The module depends only on ``models.py``: no store, no adapters, no network, no files.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache

from career_scout.models import (
    DEFAULT_MAX_AGE_DAYS,
    FitScore,
    JobPosting,
    JobRankingResult,
    RankedJob,
    RankingBreakdown,
    ResumeProfile,
    normalize_skills,
    to_utc,
)
from career_scout.skills import (
    SKILL_ALIASES,
    canonicalize_skill,
    has_internship_signal,
    skill_present_in_text,
)

_SKILL_SEARCH_TERMS: dict[str, tuple[str, ...]] = {}
for _s_alias, _s_canon in SKILL_ALIASES.items():
    _SKILL_SEARCH_TERMS.setdefault(_s_canon, (_s_canon,))
    _SKILL_SEARCH_TERMS[_s_canon] = (*_SKILL_SEARCH_TERMS[_s_canon], _s_alias)


@dataclass(frozen=True, slots=True)
class _ProfileCache:
    resume: list[str]
    must: set[str]
    role_patterns: tuple[re.Pattern[str], ...]
    regions: set[str]
    skill_terms: tuple[tuple[str, tuple[str, ...]], ...]


def _build_profile_cache(profile: ResumeProfile) -> _ProfileCache:
    resume = normalize_skills(profile.skills)
    must = {skill for skill in normalize_skills(profile.core_skills) if skill in resume}
    terms = _role_terms(profile)
    role_patterns = tuple(
        re.compile(rf"\b{re.escape(term)}\b") for term in sorted(terms)
    )
    regions = _profile_regions(profile)
    skill_terms = tuple(
        (
            skill,
            _SKILL_SEARCH_TERMS.get(canonicalize_skill(skill), (skill.casefold(),)),
        )
        for skill in resume
    )
    return _ProfileCache(
        resume=resume,
        must=must,
        role_patterns=role_patterns,
        regions=regions,
        skill_terms=skill_terms,
    )


__all__ = [
    "DEFAULT_MIN_SCORE",
    "ExperienceBand",
    "RecencyInfo",
    "SkillOverlap",
    "extract_experience_band",
    "rank_jobs",
    "score_experience",
    "score_job",
    "score_location",
    "score_recency",
    "score_skills",
]

# --------------------------------------------------------------------------------------
# Weights and policy constants — tuning knobs live here, never inline in the logic.
# --------------------------------------------------------------------------------------

WEIGHT_SKILL = 0.45
"""Skill overlap dominates: it is the only signal measured against the actual resume."""

WEIGHT_EXPERIENCE = 0.20
WEIGHT_LOCATION = 0.15
WEIGHT_RECENCY = 0.20

MUST_HAVE_SHARE = 0.6
"""Share of the skill score owned by must-have (core) skills vs. nice-to-have ones."""

GRACE_YEARS_BELOW_BAND = 1.0
"""A candidate up to this far below the band minimum stays eligible (rounding, gaps)."""

EXP_VIOLATION_SCORE_CAP = 30.0
"""Hard ceiling applied to the total when the band excludes the candidate."""

DEFAULT_MIN_SCORE = 40.0
"""Ranked entries below this are excluded. A job matching zero resume skills, with a
neutral experience signal, a matching location and a fresh date, computes
``0*0.45 + 50*0.20 + 60*0.15 + 100*0.20 = 39.5`` — deliberately below the bar."""

OFF_DOMAIN_SCORE_CAP = 30.0
"""Hard ceiling for a posting that shows no trace of the candidate's role domain.

A job that lists no skills and never mentions a role term from the resume's own titles
or core skills ("Senior Operations Manager", "Telecaller") otherwise collects neutral
credit on every unknown signal and outranks a genuine but imperfect match. The cap keeps
off-domain postings out of the shortlist while still surfacing them in ``excluded``.
"""

OVERSENIOR_SCORE_CAP = 32.0
"""Ceiling for a posting whose title asks for a level above the candidate's own.

An early-career resume matched against a "Lead Data Engineer" collects full marks on
location and recency while its years band is absent, so nothing else would demote it.
"""

NEUTRAL_SCORE = 50.0
"""Score used when a non-skill signal is genuinely unknown (no band in body, no dates)."""

UNKNOWN_SKILL_SCORE = 25.0
"""Conservative baseline when a posting exposes zero skill signals (avoids rewarding missing evidence)."""

BODY_SCAN_MIN_SKILL_LEN = 1
"""Body-text skill scan delegates to ``skills.skill_present_in_text`` which handles
short and punctuated skills (C, R, Go, C++, C#, .NET, SQL, AWS) contextually."""

BandExtractor = Callable[[str], "tuple[float, float | None, str] | None"]


@dataclass(frozen=True, slots=True)
class ExperienceBand:
    """Experience requirement parsed from the job body (or adapter body-derived fields)."""

    min_years: float | None = None
    max_years: float | None = None
    raw_text: str | None = None
    strict_minimum: bool = False

    @property
    def is_known(self) -> bool:
        return self.min_years is not None or self.max_years is not None


@dataclass(frozen=True, slots=True)
class SkillOverlap:
    """Resume skills found / not found in the job, plus the sub-score and its explanation."""

    matched: tuple[str, ...]
    missing: tuple[str, ...]
    score: float
    reason: str


@dataclass(frozen=True, slots=True)
class ExperienceAssessment:
    """Band compatibility verdict: sub-score, eligibility flag, and the parsed band."""

    score: float
    band_ok: bool
    band: ExperienceBand
    reason: str


@dataclass(frozen=True, slots=True)
class LocationAssessment:
    """Location/remote eligibility sub-score with its explanation."""

    score: float
    reason: str


@dataclass(frozen=True, slots=True)
class RecencyInfo:
    """Decayed recency sub-score; ``score``/``age_days`` are None for undated listings."""

    score: float | None
    age_days: float | None
    reason: str


# --------------------------------------------------------------------------------------
# Experience-band extraction — body text only. ``job.title`` is never read.
# --------------------------------------------------------------------------------------

_RANGE_PATTERN = re.compile(
    r"(\d+(?:\.\d+)?)\s*(?:-|–|—|\bto\b)\s*(\d+(?:\.\d+)?)\s*(?:years?|yrs?)\b",
    re.IGNORECASE,
)
# "N years" / "N+ years". Hiring copy phrases a lone figure as a minimum ("3 years of
# experience required"), so the upper bound stays None rather than pretending the
# employer wrote "exactly 3".
_SINGLE_PATTERN = re.compile(
    r"(\d+(?:\.\d+)?)\s*\+?\s*(?:years?|yrs?)\b", re.IGNORECASE
)
_EXPLICIT_MINIMUM_PATTERN = re.compile(
    r"\b(?:requires?|minimum(?: of)?|at least)\s+(\d{1,2}(?:\.\d+)?)"
    r"(?:\s*(?:-|–|—|\bto\b)\s*(\d{1,2}(?:\.\d+)?))?"
    r"\+?\s*(?:years?|yrs?)\b",
    re.IGNORECASE,
)
_NEGATED_REQUIREMENT = re.compile(
    r"\b(?:not|no|never)(?:\s+\w+){0,3}\s*$", re.IGNORECASE
)
_FRESHER_PATTERN = re.compile(r"\bfresher(s)?\b", re.IGNORECASE)
_EXPERIENCE_LABEL_PATTERN = re.compile(
    r"\bexperience\b|\bexp\.?\b|min\.?\s*years", re.IGNORECASE
)
_POSTED_DATE_NOISE_PATTERN = re.compile(
    r"\bposted\b|\bago\b|\bsince\b|\bcopyright\b", re.IGNORECASE
)


def extract_experience_band(job: JobPosting) -> ExperienceBand:
    """Parse the experience band from the job BODY; the title is never consulted.

    Sources, in order: ``job.description`` (the rendered/extracted body), then
    ``job.raw_experience_text`` (documented in models.py as body-derived), then the
    adapter-populated ``min/max_years_experience`` fields. Returns an unknown band when
    none of them carry one — unknown is reported honestly, never guessed from the title.
    """
    for body in (job.description, job.raw_experience_text):
        band = _parse_band_text(body)
        if band is not None:
            return band
    if job.min_years_experience is not None or job.max_years_experience is not None:
        return ExperienceBand(
            job.min_years_experience,
            job.max_years_experience,
            "adapter-provided band (no body text to parse)",
        )
    return ExperienceBand()


@lru_cache(maxsize=2048)
def _parse_band_text(text: str | None) -> ExperienceBand | None:
    """First matching band in one body-text source, or None when it states none."""
    if not text or not text.strip():
        return None
    for minimum in _EXPLICIT_MINIMUM_PATTERN.finditer(text):
        if _NEGATED_REQUIREMENT.search(
            text[max(0, minimum.start() - 64) : minimum.start()]
        ):
            continue
        low = float(minimum[1])
        high = float(minimum[2]) if minimum[2] else None
        if high is not None and low > high:
            low, high = high, low
        return ExperienceBand(low, high, minimum[0], strict_minimum=True)
    lines = text.splitlines()
    for needs_label, extractor in (
        (True, _range_from_line),
        (False, _range_from_line),
        (True, _single_from_line),
    ):
        band = _find_in_lines(lines, extractor, needs_label)
        if band is not None:
            return band
    # Last resort: "fresher"/"freshers" with no year range anywhere. Aggregator pages
    # carry related jobs' chips too (jobfound shows "2-4 yrs" next to "fresher"), so
    # fresher is accepted only after every range pass came up empty — which is also why
    # a title-like "Fresher" line at the top of a rendered body cannot mask a body that
    # states a real band.
    match = _FRESHER_PATTERN.search(text)
    if match:
        return ExperienceBand(0.0, 1.0, match.group(0))
    return None


def _find_in_lines(
    lines: list[str], extractor: BandExtractor, needs_label: bool
) -> ExperienceBand | None:
    """Scan body lines in text order; optionally require an experience label nearby."""
    for index, line in enumerate(lines):
        if _POSTED_DATE_NOISE_PATTERN.search(line):
            continue
        if needs_label and not _has_experience_label(lines, index):
            continue
        found = extractor(line)
        if found is not None:
            low, high, raw = found
            if _NEGATED_REQUIREMENT.search(line[: line.find(raw)]):
                continue
            return ExperienceBand(low, high, raw)
    return None


def _has_experience_label(lines: list[str], index: int) -> bool:
    """True when the line or its immediate neighbours mention experience.

    Josh Software's rendered body puts the label on its own line above the band —
    "Experience\\n4 - 5 Years\\nPosted" — so a one-line window is what catches it.
    """
    window = " ".join(lines[max(0, index - 1) : index + 2])
    return _EXPERIENCE_LABEL_PATTERN.search(window) is not None


def _range_from_line(line: str) -> tuple[float, float | None, str] | None:
    """``"4 - 5 Years"`` → (4.0, 5.0, matched text); en/em-dashes and "to" accepted."""
    match = _RANGE_PATTERN.search(line)
    if match is None:
        return None
    low, high = float(match.group(1)), float(match.group(2))
    if low > high:
        low, high = high, low  # "5-4 years" is a portal typo, not a reversed band
    return low, high, match.group(0).strip()


def _single_from_line(line: str) -> tuple[float, float | None, str] | None:
    """``"at least 5 years"`` → (5.0, None, matched text) — a lone figure means minimum."""
    match = _SINGLE_PATTERN.search(line)
    if match is None:
        return None
    return float(match.group(1)), None, match.group(0).strip()


# --------------------------------------------------------------------------------------
# Skill overlap — one vocabulary via models.normalize_skills / SKILL_ALIASES.
# --------------------------------------------------------------------------------------


def score_skills(
    profile: ResumeProfile,
    job: JobPosting,
    *,
    _cache: _ProfileCache | None = None,
) -> SkillOverlap:
    """Overlap between resume skills and the job's skill vocabulary.

    Must-have = ``profile.core_skills`` (intersected with ``profile.skills``); everything
    else in ``profile.skills`` is nice-to-have. The job's side is ``skill_hints`` +
    ``tags`` normalised through ``SKILL_ALIASES``, plus a word-boundary scan of the body
    for the resume's own skill names — so "Hibernate" on the resume matches a body saying
    "Hibernate/JPA" even when the portal sent no skill tags.
    """
    resume = _cache.resume if _cache is not None else normalize_skills(profile.skills)
    if not resume:
        return SkillOverlap((), (), NEUTRAL_SCORE, "resume lists no skills to match")
    must = (
        _cache.must
        if _cache is not None
        else {
            skill for skill in normalize_skills(profile.core_skills) if skill in resume
        }
    )
    tokens = normalize_skills([*job.skill_hints, *job.tags])
    vocabulary = set(tokens)
    skill_terms = _cache.skill_terms if _cache is not None else None
    vocabulary |= _body_skill_hits(resume, job.description, skill_terms=skill_terms)
    vocabulary |= _body_skill_hits(
        resume, job.raw_experience_text, skill_terms=skill_terms
    )
    matched = tuple(skill for skill in resume if skill in vocabulary)
    missing = tuple(skill for skill in resume if skill not in vocabulary)
    if not vocabulary:
        return SkillOverlap(
            matched,
            missing,
            UNKNOWN_SKILL_SCORE,
            "job exposes no skill signals; overlap unknown",
        )
    score = _combine_must_and_nice(resume, must, matched, len(vocabulary))
    must_matched = len([skill for skill in must if skill in vocabulary])
    must_note = f" (must-have {must_matched}/{len(must)})" if must else ""
    return SkillOverlap(
        matched,
        missing,
        score,
        f"matched {len(matched)}/{len(resume)} resume skills{must_note}",
    )


def _combine_must_and_nice(
    resume: list[str],
    must: set[str],
    matched: tuple[str, ...],
    vocabulary_size: int,
) -> float:
    """0.6·must-coverage + 0.4·nice-coverage, dropping a group the job never asks for.

    Coverage is two-sided: the denominator is the smaller of the resume group and the
    job's own skill vocabulary. Dividing by the resume's whole skill list (34 for a
    typical resume) meant a perfect Java/Spring Boot match against a four-skill posting
    scored 3% — the posting was punished for the candidate knowing more than it asked.

    A nice-to-have group the posting never mentions is dropped rather than scored 0:
    a Java/Spring Boot job should not lose 40% of its skill score for omitting React.
    """
    nice = [skill for skill in resume if skill not in must]
    must_coverage = _group_coverage(sorted(must), matched, vocabulary_size)
    nice_coverage = _group_coverage(nice, matched, vocabulary_size)
    if must_coverage is not None and nice_coverage is not None:
        nice_is_relevant = any(skill in matched for skill in nice)
        if nice_is_relevant:
            return round(
                MUST_HAVE_SHARE * must_coverage + (1 - MUST_HAVE_SHARE) * nice_coverage,
                1,
            )
        return round(must_coverage, 1)
    if must_coverage is not None:
        return round(must_coverage, 1)
    if nice_coverage is not None:
        return round(nice_coverage, 1)
    return NEUTRAL_SCORE


def _group_coverage(
    group: list[str], matched: tuple[str, ...], vocabulary_size: int
) -> float | None:
    """Percent of the smaller side covered; ``None`` for an empty group."""
    if not group:
        return None
    denominator = max(1, min(len(group), vocabulary_size))
    hits = sum(1 for skill in group if skill in matched)
    return 100.0 * hits / denominator


def _job_skill_vocabulary(resume: list[str], job: JobPosting) -> set[str]:
    """Normalised skills the job itself claims: structured tags plus a body-text scan."""
    tokens = normalize_skills([*job.skill_hints, *job.tags])
    vocabulary = set(tokens)
    vocabulary |= _body_skill_hits(resume, job.description)
    vocabulary |= _body_skill_hits(resume, job.raw_experience_text)
    return vocabulary


def _body_skill_hits(
    resume: list[str],
    description: str | None,
    *,
    skill_terms: tuple[tuple[str, tuple[str, ...]], ...] | None = None,
) -> set[str]:
    """Resume skills appearing in body text via unified boundary/contextual matching."""
    if not description:
        return set()
    lowered = description.casefold()
    if skill_terms is not None:
        return {
            skill
            for skill, needles in skill_terms
            if len(skill) >= BODY_SCAN_MIN_SKILL_LEN
            and any(n in lowered for n in needles)
            and skill_present_in_text(description, skill)
        }
    return {
        skill
        for skill in resume
        if len(skill) >= BODY_SCAN_MIN_SKILL_LEN
        and any(
            n in lowered
            for n in _SKILL_SEARCH_TERMS.get(
                canonicalize_skill(skill), (skill.casefold(),)
            )
        )
        and skill_present_in_text(description, skill)
    }


# --------------------------------------------------------------------------------------
# Experience-band compatibility
# --------------------------------------------------------------------------------------


def score_experience(
    profile: ResumeProfile, band: ExperienceBand
) -> ExperienceAssessment:
    """Compare the candidate's years against the body-parsed band.

    Below-minimum by more than the grace period is the only hard violation: it flips
    ``band_ok`` False (the shortlist excludes it) and caps the total. Being above the
    band is overqualification — visible in the score, but still eligible.
    """
    if not band.is_known:
        return ExperienceAssessment(
            NEUTRAL_SCORE, True, band, "no experience requirement found in the job body"
        )
    years = profile.years_experience
    if years is None:
        return ExperienceAssessment(
            NEUTRAL_SCORE,
            True,
            band,
            "resume states no years of experience; band not applied",
        )
    band_text = _format_band(band)
    if band.min_years is not None and years < band.min_years:
        return _assess_below_band(band, years)
    if band.max_years is not None and years > band.max_years:
        return ExperienceAssessment(
            50.0,
            True,
            band,
            f"body band {band_text} tops out below your {_fmt_years(years)} yrs"
            " — overqualified but eligible",
        )
    return ExperienceAssessment(
        100.0,
        True,
        band,
        f"body band {band_text} includes your {_fmt_years(years)} yrs",
    )


def _assess_below_band(band: ExperienceBand, years: float) -> ExperienceAssessment:
    """Below-minimum: within the grace stays eligible; beyond it is the hard violation."""
    gap = band.min_years - years  # safe: only called from the years < min_years branch
    if not band.strict_minimum and gap <= GRACE_YEARS_BELOW_BAND:
        return ExperienceAssessment(
            60.0,
            True,
            band,
            f"body band {_format_band(band)} slightly above your {_fmt_years(years)} yrs"
            f" (within {GRACE_YEARS_BELOW_BAND}-yr grace)",
        )
    return ExperienceAssessment(
        0.0,
        False,
        band,
        f"body band {_format_band(band)} excludes your {_fmt_years(years)} yrs"
        " — experience-band violation",
    )


def _format_band(band: ExperienceBand) -> str:
    low, high = band.min_years, band.max_years
    if low is not None and high is not None:
        return f"{_fmt_years(low)}-{_fmt_years(high)} yrs"
    if low is not None:
        return f"{_fmt_years(low)}+ yrs"
    if high is not None:
        return f"up to {_fmt_years(high)} yrs"
    return "unknown"


def _fmt_years(value: float) -> str:
    return str(int(value)) if value.is_integer() else f"{value:g}"


# --------------------------------------------------------------------------------------
# Location / remote eligibility
# --------------------------------------------------------------------------------------

_REMOTE_TOKENS = ("remote", "anywhere", "worldwide", "work from home", "wfh")


def score_location(profile: ResumeProfile, job: JobPosting) -> LocationAssessment:
    """Eligibility from the candidate's locations and remote preference.

    A location overlap always wins (being in your city is workable under any
    preference). Otherwise remote-preference decides; unknown preferences get neutral
    scores so an uninformative posting is neither rewarded nor punished.
    """
    overlap = _location_overlap(job, profile)
    remote = _job_is_remote(job)
    if overlap:
        note = "remote" if remote else "on-site/hybrid"
        return LocationAssessment(100.0, f"{note} job in your listed location")
    preference = profile.remote_preference
    if preference == "remote":
        score, note = {
            True: (100.0, "remote job"),
            None: (60.0, "remote status unstated"),
            False: (30.0, "on-site job but you prefer remote"),
        }[remote]
    elif preference in ("hybrid", "onsite"):
        score, note = {
            True: (70.0, "remote job; you prefer hybrid/onsite"),
            None: (60.0, "location unknown"),
            False: (35.0, "on-site elsewhere; no matching location"),
        }[remote]
    elif preference == "flexible":
        score, note = {
            True: (85.0, "remote job; flexible preference"),
            None: (60.0, "location unknown"),
            False: (45.0, "on-site elsewhere; flexible preference"),
        }[remote]
    else:  # "unknown"
        score, note = {
            True: (80.0, "remote job; preference unstated"),
            None: (60.0, "location unknown"),
            False: (50.0, "on-site elsewhere; preference unstated"),
        }[remote]
    return LocationAssessment(score, note)


def _job_is_remote(job: JobPosting) -> bool | None:
    """Tri-state remoteness: declared flag, remote wording in locations, else unknown."""
    if job.is_remote is not None:
        return job.is_remote
    joined = " ".join(job.locations).casefold()
    if any(token in joined for token in _REMOTE_TOKENS):
        return True
    return False if job.locations else None


def _location_overlap(job: JobPosting, profile: ResumeProfile) -> bool:
    """Case-insensitive containment either way: "Pune" ⊂ "Pune, Maharashtra"."""
    job_locations = [location.casefold() for location in job.locations]
    for wanted in profile.locations:
        needle = wanted.casefold()
        if any(needle in location or location in needle for location in job_locations):
            return True
    return False


# --------------------------------------------------------------------------------------
# Recency decay — `now` is injected; the clock is never read here.
# --------------------------------------------------------------------------------------


def score_recency(
    posted_at: datetime | None,
    *,
    now: datetime,
    max_age_days: int = DEFAULT_MAX_AGE_DAYS,
) -> RecencyInfo:
    """Linear decay inside the window (100 → 50), steeper decay with a floor beyond it.

    Undated postings return ``score=None`` (never a fabricated recency): ``FitScore``
    forbids ``recency_score > 0`` when ``posted_at is None``, and the ranking sorts them
    below every dated entry at an equal total.
    """
    if posted_at is None:
        return RecencyInfo(
            None, None, "undated listing — no recency credit; never shown as latest"
        )
    age_days = max(
        0.0, (to_utc(now) - to_utc(posted_at)).total_seconds() / 86_400.0
    )  # clamp: a portal posting dated in the future (clock skew) ages as "just now"
    if age_days <= max_age_days:
        score = 100.0 - 50.0 * (age_days / max_age_days)
        reason = (
            f"posted {age_days:.1f} days ago (within the {max_age_days}-day window)"
        )
    else:
        score = max(10.0, 50.0 - 2.0 * (age_days - max_age_days))
        reason = (
            f"posted {age_days:.1f} days ago — older than the {max_age_days}-day window"
        )
    return RecencyInfo(round(score, 1), round(age_days, 2), reason)


# --------------------------------------------------------------------------------------
# One posting → one FitScore, with its own explanation
# --------------------------------------------------------------------------------------


def score_job(
    profile: ResumeProfile,
    job: JobPosting,
    *,
    now: datetime,
    max_age_days: int = DEFAULT_MAX_AGE_DAYS,
    _cache: _ProfileCache | None = None,
) -> FitScore:
    """Weighted combination of the four components, capped when the band excludes.

    ``recency=None`` (undated) contributes zero rather than a neutral share, so an
    undated posting cannot equal a freshly dated one on total score.
    """
    skills = score_skills(profile, job, _cache=_cache)
    experience = score_experience(profile, extract_experience_band(job))
    if (
        profile.seniority_band == "intern"
        and experience.band_ok
        and experience.score == NEUTRAL_SCORE
        and has_internship_signal(job.title, job.employment_types)
    ):
        experience = ExperienceAssessment(
            85.0,
            True,
            experience.band,
            "internship designation matches internship profile",
        )
    location = score_location(profile, job)
    recency = score_recency(job.posted_at, now=now, max_age_days=max_age_days)
    eligibility, eligibility_reasons = assess_eligibility(
        profile, job, experience, _cand_regions=_cache.regions if _cache else None
    )
    total = _combine_total(
        skills.score, experience.score, location.score, recency.score
    )
    if not experience.band_ok:
        total = min(total, EXP_VIOLATION_SCORE_CAP)
    if _is_off_domain(
        profile, job, skills, _role_patterns=_cache.role_patterns if _cache else None
    ):
        total = min(total, OFF_DOMAIN_SCORE_CAP)
    if _oversenior_for_profile(profile, job):
        total = min(total, OVERSENIOR_SCORE_CAP)
    if _has_title_stack_conflict(profile, job):
        total = min(total, OFF_DOMAIN_SCORE_CAP)
    if eligibility == "incompatible":
        total = min(total, EXP_VIOLATION_SCORE_CAP)
    return FitScore(
        score=total,
        skill_score=skills.score,
        experience_score=experience.score,
        location_score=location.score,
        recency_score=recency.score,
        matched_skills=list(skills.matched),
        missing_skills=list(skills.missing),
        exp_band_ok=experience.band_ok,
        posted_age_days=recency.age_days,
        why=_build_why(skills, experience, location, recency),
        eligibility=eligibility,
        eligibility_reasons=eligibility_reasons,
        breakdown=RankingBreakdown(
            skill_score=skills.score,
            experience_score=experience.score,
            location_score=location.score,
            recency_score=recency.score,
            matched_skills=list(skills.matched),
            missing_skills=list(skills.missing),
            skill_note=skills.reason,
            experience_note=experience.reason,
            location_note=location.reason,
            recency_note=recency.reason,
            eligibility=eligibility,
            eligibility_reasons=eligibility_reasons,
        ),
    )


_TITLE_STACK_MARKERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ruby", re.compile(r"\bruby(?:\s+on\s+rails)?\b|\brails\b", re.IGNORECASE)),
    ("go", re.compile(r"\(\s*go\s*\)|\bgolang\b", re.IGNORECASE)),
    ("java", re.compile(r"\bjava\b", re.IGNORECASE)),
    (
        "c#",
        re.compile(
            r"(?<![A-Za-z0-9_+#.])c#(?![A-Za-z0-9_+#.])|\b\.net\b", re.IGNORECASE
        ),
    ),
    ("php", re.compile(r"\bphp\b|\blaravel\b", re.IGNORECASE)),
    ("rust", re.compile(r"\brust\b", re.IGNORECASE)),
    ("scala", re.compile(r"\bscala\b", re.IGNORECASE)),
    ("swift", re.compile(r"\bswift\b|\bios\b", re.IGNORECASE)),
    ("kotlin", re.compile(r"\bkotlin\b|\bandroid\b", re.IGNORECASE)),
)


def _has_title_stack_conflict(profile: ResumeProfile, job: JobPosting) -> bool:
    """True when the job title explicitly targets a primary language the candidate lacks."""
    title = job.title or ""
    if not title:
        return False
    cand_skills = {canonicalize_skill(s) for s in profile.skills}
    for lang, pat in _TITLE_STACK_MARKERS:
        if pat.search(title) and lang not in cand_skills:
            if any(
                skill_present_in_text(title, cs) for cs in (profile.core_skills or ())
            ):
                continue
            return True
    return False


_SOFTWARE_ROLE_TITLE_RE = re.compile(
    r"\b(?:software\s+(?:engineer|developer|intern)|backend\s+(?:engineer|developer)|"
    r"frontend\s+(?:engineer|developer)|full[\s-]?stack\s+(?:engineer|developer)|"
    r"sde|swe|devops|sre|platform\s+engineer|cloud\s+engineer)\b",
    re.IGNORECASE,
)


def _is_off_domain(
    profile: ResumeProfile,
    job: JobPosting,
    skills: SkillOverlap,
    *,
    _role_patterns: tuple[re.Pattern[str], ...] | None = None,
) -> bool:
    """True when the posting shows no trace of the candidate's role domain."""
    if len(skills.matched) >= 3:
        return False
    title = (job.title or "").casefold()
    if _SOFTWARE_ROLE_TITLE_RE.search(title) and any(
        _SOFTWARE_ROLE_TITLE_RE.search(t) for t in (profile.titles or ())
    ):
        return False
    if _role_patterns is not None:
        if not _role_patterns:
            return False
        return not any(pat.search(title) for pat in _role_patterns)
    terms = _role_terms(profile)
    if not terms:
        return False
    return not any(re.search(rf"\b{re.escape(term)}\b", title) for term in terms)


_SENIOR_TITLE_MARKERS = (
    "senior",
    "sr.",
    "sr ",
    "lead",
    "principal",
    "architect",
    "head of",
    "head,",
    "director",
    "manager",
    "staff ",
    "vice president",
    "vp ",
    "vp,",
    "rvp",
    "avp",
    "svp",
    "evp",
    "chief",
    "c-level",
    "cto",
    "cio",
)

_EXEC_SENIOR_MARKERS = (
    "vice president",
    "vp ",
    "vp,",
    "rvp",
    "avp",
    "svp",
    "evp",
    "director",
    "head of",
    "chief",
    "engineering manager",
    "manager",
    "staff ",
    "principal",
)

_REGION_KEYWORDS: dict[str, tuple[str, ...]] = {
    "usa": (
        "usa",
        "us",
        "united states",
        "san francisco",
        "new york",
        "seattle",
        "austin",
        "boston",
        "california",
        "palo alto",
        "denver",
        "chicago",
        "honolulu",
        "washington, d.c.",
        "washington dc",
        "washington, d.c",
        "d.c",
        "dc",
        "ca",
        "co",
        "hi",
        "il",
        "wa",
        "ny",
        "tx",
        "ma",
    ),
    "uk": ("uk", "united kingdom", "london", "manchester"),
    "canada": ("canada", "toronto", "vancouver", "montreal"),
    "north_america": ("north america", "amer"),
    "latam": (
        "latin america",
        "latam",
        "south america",
        "brazil",
        "sao paulo",
        "mexico",
        "argentina",
    ),
    "eu": ("eu", "europe", "european union", "eea"),
    "germany": ("germany", "berlin", "munich"),
    "france": ("france", "paris", "strasbourg"),
    "netherlands": ("netherlands", "amsterdam"),
    "spain": ("spain", "barcelona"),
    "ireland": ("ireland", "dublin"),
    "romania": ("romania", "bucharest"),
    "poland": ("poland",),
    "sweden": ("sweden",),
    "greece": ("greece",),
    "lithuania": ("lithuania",),
    "switzerland": ("switzerland", "zurich", "zürich"),
    "emea": ("emea", "dubai", "uae", "egypt", "south africa"),
    "apac": (
        "apac",
        "asia",
        "singapore",
        "seoul",
        "south korea",
        "tokyo",
        "sydney",
        "melbourne",
        "australia",
        "new zealand",
        "american samoa",
    ),
    "chile": ("chile",),
    "india": (
        "india",
        "bengaluru",
        "bangalore",
        "pune",
        "hyderabad",
        "mumbai",
        "delhi",
        "gurgaon",
        "gurugram",
        "noida",
        "chennai",
        "ahmedabad",
        "kochi",
        "kolkata",
    ),
}

_WORLDWIDE_RE = re.compile(
    r"\b(?:anywhere\s+in\s+the\s+world|worldwide|global|work\s+from\s+anywhere)\b",
    re.IGNORECASE,
)

_GEO_RESTRICTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "usa",
        re.compile(
            r"\b(?:usa?\s+only|us\s+residents?\s+only|united\s+states\s+only|"
            r"remote\s+in\s+(?:the\s+)?(?:usa?|united\s+states)|"
            r"usa?\s*[-–]\s*remote\s+eligible|san\s+francisco\s+bay\s+area\s+or\s+remote\s*\(west\s+coast)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "uk",
        re.compile(
            r"\b(?:uk\s+only|united\s+kingdom\s+only|based\s+in\s+the\s+uk)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "canada",
        re.compile(
            r"\b(?:canada\s+only|remote\s+in\s+canada|"
            r"only\s+(?:open\s+to\s+)?candidates\s+(?:residing|based)\s+in\s+canada)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "north_america",
        re.compile(
            r"\b(?:north\s+america\s+only|us\s*/\s*canada\s+only|amer\s+only)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "latam",
        re.compile(
            r"\b(?:latin\s+america\s+only|latam\s+only|south\s+america\s+only)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "eu",
        re.compile(
            r"\b(?:eu\s+only|europe\s+only|european\s+union\s+only|eea\s+only)\b",
            re.IGNORECASE,
        ),
    ),
    ("emea", re.compile(r"\b(?:emea\s+only|emea)\b", re.IGNORECASE)),
    ("apac", re.compile(r"\b(?:apac\s+only|asia\s+only|apac)\b", re.IGNORECASE)),
    (
        "india",
        re.compile(
            r"\b(?:india\s+only|anywhere\s+in\s+india|pan\s+india)\b", re.IGNORECASE
        ),
    ),
)


_REGION_KEYWORD_RES: dict[str, re.Pattern[str]] = {
    region: re.compile(
        r"\b(?:" + "|".join(re.escape(t) for t in terms) + r")\b",
        re.IGNORECASE,
    )
    for region, terms in _REGION_KEYWORDS.items()
}
_EU_COUNTRIES = frozenset(
    {"germany", "france", "netherlands", "spain", "ireland", "poland", "sweden"}
)

_WORK_AUTH_RE = re.compile(
    r"\b(?:authori[sz](?:ed|ation)\s+to\s+work|work\s+authori[sz]ation|"
    r"(?:unable to|cannot|do not|no)\s+(?:provide\s+)?(?:visa\s+)?sponsor(?:ship)?)\b",
    re.IGNORECASE,
)
_MANAGEMENT_TITLE_RE = re.compile(
    r"\b(?:engineering manager|manager(?:\s+[IV]+)?,\s+engineering|"
    r"director of engineering|head of engineering|vice president of engineering)\b",
    re.IGNORECASE,
)
_IC_TARGET_RE = re.compile(
    r"\b(?:engineer|developer|architect|programmer|sre)\b", re.IGNORECASE
)
_MANAGEMENT_TARGET_RE = re.compile(
    r"\b(?:manager|director|head|vp|president|chief)\b", re.IGNORECASE
)
_REMOTE_TITLE_REGION_RE = re.compile(r"\|\s*([^|]+?)\s*\|\s*remote\b", re.IGNORECASE)
_GEO_REQUIREMENT_WORD_RE = re.compile(
    r"\b(?:only|remote|based|anywhere|pan)\b", re.IGNORECASE
)
_GEO_EXCLUSIONS_RE = re.compile(
    r"\b(?:except(?:\s+for)?|excluding|not\s+(?:available|eligible)\s+in)"
    r"\s+(?:the\s+)?([^.;!\n]+)",
    re.IGNORECASE,
)


def _profile_regions(profile: ResumeProfile) -> set[str]:
    regions: set[str] = set()
    for loc in profile.locations:
        low = loc.casefold().strip()
        if not low or low == "remote":
            continue
        for region, pat in _REGION_KEYWORD_RES.items():
            if pat.search(low):
                regions.add(region)
        if "india" in regions:
            regions.update({"apac"})
        if "usa" in regions or "canada" in regions:
            regions.add("north_america")
        if regions & _EU_COUNTRIES:
            regions.add("eu")
        if regions & {"uk", "eu", "switzerland"}:
            regions.add("emea")
    return regions


def _job_required_regions(job: JobPosting) -> tuple[set[str], list[set[str]], bool]:
    """Read structured location and explicit hiring geography separately."""
    loc_text = " ; ".join(job.locations)
    description = job.description or ""
    worldwide = bool(_WORLDWIDE_RE.search(loc_text))
    locations: set[str] = set()
    requirements: set[str] = set()
    title_region = _REMOTE_TITLE_REGION_RE.search(job.title)
    if title_region:
        for region, pattern in _REGION_KEYWORD_RES.items():
            if pattern.fullmatch(title_region[1].strip()):
                locations.add(region)
    has_restriction_word = bool(_GEO_REQUIREMENT_WORD_RE.search(description))
    for region, pat in _GEO_RESTRICTION_PATTERNS:
        if pat.search(loc_text):
            locations.add(region)
        if (
            has_restriction_word
            and pat.search(description)
            and (
                region not in ("emea", "apac")
                or re.search(rf"\b{region}\s+only\b", description, re.IGNORECASE)
            )
        ):
            requirements.add(region)

    if not locations and not worldwide:
        for region, pat in _REGION_KEYWORD_RES.items():
            if pat.search(loc_text):
                locations.add(region)

    requirement_groups = [requirements] if requirements else []
    if len(requirements) > 1:
        requirement_groups = [
            matches
            for clause in re.split(r"[;.!?\n]+", description)
            if (
                matches := {
                    region
                    for region, pattern in _GEO_RESTRICTION_PATTERNS
                    if region in requirements
                    and pattern.search(clause)
                    and (
                        region not in ("emea", "apac")
                        or re.search(rf"\b{region}\s+only\b", clause, re.IGNORECASE)
                    )
                }
            )
        ] or requirement_groups
    return locations, requirement_groups, worldwide


def assess_eligibility(
    profile: ResumeProfile,
    job: JobPosting,
    experience: ExperienceAssessment,
    *,
    _cand_regions: set[str] | None = None,
) -> tuple[str, list[str]]:
    """Classify posting eligibility as ``eligible``, ``incompatible``, or ``unknown``."""
    reasons: list[str] = []
    incompatible = False
    unknown = experience.band.is_known and profile.years_experience is None
    if unknown:
        reasons.append("Candidate experience needs confirmation.")

    if not experience.band_ok:
        incompatible = True
        reasons.append(experience.reason)

    title_padded = f" {(job.title or '').casefold()} "
    if (
        profile.seniority_band == "intern"
        and profile.titles
        and all(has_internship_signal(title, ()) for title in profile.titles)
        and not has_internship_signal(job.title, job.employment_types)
    ):
        incompatible = True
        reasons.append(
            "profile targets internships and the posting has no internship designation"
        )
    elif profile.seniority_band == "intern" and any(
        m in title_padded for m in _SENIOR_TITLE_MARKERS
    ):
        incompatible = True
        reasons.append("title seniority is incompatible with internship profile")
    elif profile.seniority_band in ("early_career", "unknown") and any(
        m in title_padded for m in _EXEC_SENIOR_MARKERS
    ):
        incompatible = True
        reasons.append(
            "executive/management/staff seniority incompatible with early-career profile"
        )
    elif (
        profile.seniority_band == "mid"
        and (profile.years_experience or 0.0) < 4.0
        and any(
            m in title_padded
            for m in (
                "staff ",
                "principal",
                "director",
                "vice president",
                "vp ",
                "vp,",
                "head of",
            )
        )
    ):
        incompatible = True
        reasons.append(
            "staff/principal/executive title incompatible with mid-level experience"
        )
    elif (
        _MANAGEMENT_TITLE_RE.search(job.title)
        and profile.titles
        and all(_IC_TARGET_RE.search(title) for title in profile.titles)
        and not any(_MANAGEMENT_TARGET_RE.search(title) for title in profile.titles)
    ):
        incompatible = True
        reasons.append(
            "engineering management role conflicts with individual contributor targets"
        )

    if (
        not incompatible
        and profile.seniority_band != "unknown"
        and _oversenior_for_profile(profile, job)
    ):
        incompatible = True
        reasons.append("Posting seniority conflicts with the candidate profile.")

    remote = _job_is_remote(job)
    cand_regions = (
        _cand_regions if _cand_regions is not None else _profile_regions(profile)
    )
    location_regions, requirements, is_worldwide = _job_required_regions(job)
    req_regions = set().union(*requirements) if requirements else location_regions
    description = job.description or ""
    if _WORK_AUTH_RE.search(description):
        unknown = True
        reasons.append("work authorization requirement requires candidate confirmation")

    if remote is True:
        excluded_regions = {
            region
            for clause in _GEO_EXCLUSIONS_RE.findall(
                "\n".join((*job.locations, description))
            )
            for region, pattern in _REGION_KEYWORD_RES.items()
            if pattern.search(clause)
        }
        if cand_regions & excluded_regions:
            incompatible = True
            reasons.append("candidate region is explicitly excluded from remote hiring")
        elif excluded_regions and not cand_regions:
            unknown = True
            reasons.append(
                "remote hiring excludes locations; candidate country unstated"
            )
        for regions in (location_regions, *requirements):
            if not regions:
                continue
            if not cand_regions:
                unknown = True
                reasons.append(
                    "remote hiring region restricted; candidate country unstated"
                )
            elif (
                not (cand_regions & regions)
                and "eu" in cand_regions
                and (regions & _EU_COUNTRIES and not cand_regions & _EU_COUNTRIES)
            ):
                unknown = True
                reasons.append("candidate's specific European country is unstated")
            elif not (cand_regions & regions):
                incompatible = True
                reasons.append(
                    f"remote region restricted to {', '.join(sorted(regions))}"
                )
        if not is_worldwide and not req_regions:
            unknown = True
            reasons.append("remote eligibility unstated (location uncertain)")
    elif remote is False and not _location_overlap(job, profile) and job.locations:
        if req_regions and cand_regions and not (cand_regions & req_regions):
            incompatible = True
            reasons.append(
                f"on-site country ({', '.join(sorted(req_regions))}) does not match candidate region"
            )
        elif profile.remote_preference == "remote":
            unknown = True
            reasons.append("on-site job in another city (candidate prefers remote)")
        else:
            unknown = True
            reasons.append(
                "on-site city differs from candidate location (relocation may be required)"
            )
    elif remote is None and (not job.locations or not _location_overlap(job, profile)):
        if req_regions and cand_regions and not (cand_regions & req_regions):
            incompatible = True
            reasons.append(f"location restricted to {', '.join(sorted(req_regions))}")
        elif req_regions and cand_regions and (cand_regions & req_regions):
            pass
        else:
            unknown = True
            reasons.append("workplace remoteness and regional eligibility unstated")

    if incompatible:
        return "incompatible", reasons
    if unknown:
        return "unknown", reasons
    return "eligible", reasons


def _oversenior_for_profile(profile: ResumeProfile, job: JobPosting) -> bool:
    """True when the title asks for a level well above the candidate's."""
    title = f" {(job.title or '').casefold()} "
    if profile.seniority_band in ("intern", "early_career", "unknown"):
        return any(marker in title for marker in _SENIOR_TITLE_MARKERS)
    if profile.seniority_band == "mid" and (profile.years_experience or 0.0) <= 3.0:
        return any(
            marker in title
            for marker in ("senior", "sr.", "sr ", "staff ", "principal", "lead")
        )
    return False


_GENERIC_ROLE_WORDS = frozenset(
    {
        # Role scaffolding that says nothing about the domain.
        "and",
        "the",
        "with",
        "for",
        "full",
        "stack",
        "software",
        "engineer",
        "engineer.",
        "developer",
        "development",
        "dev",
        "intern",
        "trainee",
        "associate",
        "graduate",
        "entry",
        "level",
        "senior",
        "junior",
        "lead",
        "staff",
        "principal",
        "manager",
        "data",
        "api",
        "system",
        "systems",
        "services",
        "service",
        "platform",
        "product",
        "team",
        "application",
        "applications",
        "web",
        "mobile",
        "cloud",
        "tech",
    }
)


def _role_terms(profile: ResumeProfile) -> set[str]:
    """Lowercased domain terms from the resume's titles and core skills.

    Two shapes only, because ambiguous words are the failure mode: a multi-word core
    skill stays whole ("spring security", "rest api") so it cannot match ordinary prose,
    and a single word is kept only when it is neither generic role scaffolding
    ("developer", "engineer") nor a word that also reads as English ("security",
    "rest"). Titles contribute nothing whole — a title is a role, not a technology —
    so they are split and filtered.
    """
    terms: set[str] = set()
    for phrase in profile.core_skills or []:
        folded = phrase.casefold().strip()
        if not folded:
            continue
        if " " in folded or len(folded) >= 3 and folded not in _GENERIC_ROLE_WORDS:
            terms.add(folded)
    for phrase in profile.titles or []:
        for word in re.split(r"[^a-z0-9+#.]+", phrase.casefold()):
            if len(word) >= 3 and word not in _GENERIC_ROLE_WORDS:
                terms.add(word)
    return terms


def _combine_total(
    skill: float, experience: float, location: float, recency: float | None
) -> float:
    recency_component = recency if recency is not None else 0.0
    total = (
        WEIGHT_SKILL * skill
        + WEIGHT_EXPERIENCE * experience
        + WEIGHT_LOCATION * location
        + WEIGHT_RECENCY * recency_component
    )
    return round(min(100.0, max(0.0, total)), 1)


def _build_why(
    skills: SkillOverlap,
    experience: ExperienceAssessment,
    location: LocationAssessment,
    recency: RecencyInfo,
) -> str:
    """One human-readable sentence: what matched, what the band said, where, how fresh."""
    parts = [skills.reason, experience.reason, location.reason, recency.reason]
    if skills.missing:
        preview = ", ".join(skills.missing[:4])
        suffix = ", …" if len(skills.missing) > 4 else ""
        parts.append(f"missing: {preview}{suffix}")
    return "; ".join(parts) + "."


# --------------------------------------------------------------------------------------
# The shortlist — deterministic total ordering, always the named envelope
# --------------------------------------------------------------------------------------


def rank_jobs(
    profile: ResumeProfile,
    jobs: "list[JobPosting] | tuple[JobPosting, ...]",
    *,
    now: datetime,
    max_age_days: int = DEFAULT_MAX_AGE_DAYS,
    min_score: float = DEFAULT_MIN_SCORE,
) -> JobRankingResult:
    """Score every posting and split it into the ranked shortlist and the excluded set.

    ``ranked`` holds entries with ``exp_band_ok=True`` and ``score >= min_score``;
    everything else — band violations first-class among them — lands in ``excluded``
    with its full ``FitScore``, so nothing disappears silently. Both lists share the
    same total ordering: descending score, then dated-before-undated, then newest
    first, then ``canonical_url`` ascending. A re-run on the same inputs produces the
    identical shortlist.
    """
    if not profile.is_usable:
        return JobRankingResult(
            success=False,
            error="resume profile has no skills to rank against; parse a resume first",
            max_age_days=max_age_days,
            generated_at=to_utc(now),
        )
    cache = _build_profile_cache(profile)
    entries = [
        RankedJob(
            job=job,
            fit=score_job(
                profile, job, now=now, max_age_days=max_age_days, _cache=cache
            ),
        )
        for job in jobs
    ]
    ranked, excluded = _partition_and_sort(entries, min_score)
    recommended = [e for e in ranked if e.fit.eligibility == "eligible"]
    review_required = [e for e in ranked if e.fit.eligibility == "unknown"]
    return JobRankingResult(
        ranked=ranked,
        recommended=recommended,
        review_required=review_required,
        excluded=excluded,
        max_age_days=max_age_days,
        notes=_ranking_notes(ranked, excluded),
        generated_at=to_utc(now),
    )


def _partition_and_sort(
    entries: list[RankedJob], min_score: float
) -> tuple[list[RankedJob], list[RankedJob]]:
    """Split scored entries into shortlist vs. excluded; both share one total ordering."""
    ranked = sorted(
        (
            entry
            for entry in entries
            if entry.fit.exp_band_ok
            and entry.fit.eligibility != "incompatible"
            and entry.fit.score >= min_score
        ),
        key=_rank_sort_key,
    )
    excluded = sorted(
        (
            entry
            for entry in entries
            if not entry.fit.exp_band_ok
            or entry.fit.eligibility == "incompatible"
            or entry.fit.score < min_score
        ),
        key=_rank_sort_key,
    )
    return ranked, excluded


def _rank_sort_key(entry: RankedJob) -> tuple[float, int, float, str]:
    """Total ordering: score desc → dated before undated → newest first → URL asc.

    The dated/undated component is what guarantees an undated listing can never present
    as "latest": at equal scores it always sorts after every dated posting, and among
    themselves undated entries fall through to the URL tiebreak (no fabricated order).
    """
    job, fit = entry.job, entry.fit
    dated_rank = 0 if job.has_posted_at else 1
    newest_first = -job.posted_at.timestamp() if job.posted_at is not None else 0.0
    return (-fit.score, dated_rank, newest_first, job.canonical_url)


def _ranking_notes(ranked: list[RankedJob], excluded: list[RankedJob]) -> list[str]:
    """Caveats the caller must see: why entries were held back, and what that means."""
    notes = []
    violations = sum(1 for entry in excluded if not entry.fit.exp_band_ok)
    elig_excluded = sum(
        1 for entry in excluded if entry.fit.eligibility == "incompatible"
    )
    uncertain = sum(1 for entry in ranked if entry.fit.eligibility == "unknown")
    undated = sum(1 for entry in ranked if entry.job.is_undated)
    if violations:
        notes.append(
            f"{violations} posting(s) excluded for experience-band violations (see `excluded`)"
        )
    if elig_excluded:
        notes.append(
            f"{elig_excluded} posting(s) excluded for explicit eligibility incompatibility"
        )
    if uncertain:
        notes.append(
            f"{uncertain} shortlist posting(s) have uncertain regional/remote eligibility"
        )
    if undated:
        notes.append(
            f"{undated} undated posting(s) in the shortlist carry no recency credit"
        )
    return notes
