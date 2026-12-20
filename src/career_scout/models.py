"""Canonical domain models for career-scout-mcp — the shared kernel of the pipeline.

Every other module imports this file, so it imports nothing from ``career_scout``.
Standard library and pydantic only.

Each rule encoded here exists because the naive version produced a wrong answer during
recon (see docs/PORTAL-RECON.md):

* ``posted_at`` is an ISO-8601 **UTC** datetime or ``None``. Undated listings are explicit
  (``has_posted_at is False`` / ``is_undated is True``) so they can never be presented as
  "latest", and portal sentinels such as ``"N/A"``, ``""``, epoch 0 or a pre-1980 placeholder
  date become ``None`` rather than a fabricated date.
* ``SourceHealth.status`` is a closed ``Literal`` and ``reason`` is mandatory, so an empty job
  list can never be the only evidence that a portal was consulted.
* ``VerificationResult`` cannot claim ``is_live=True`` without matched content tokens, and
  cannot carry a ``block_marker`` while claiming to be live — the status/length-only verifier
  that reported 8 dead Hirist pages as LIVE is not expressible in this model.
* Tools return one named ``*Result`` envelope, never a bare list, because the MCP SDK wraps a
  bare list in a generic ``{"result": [...]}`` key instead of a self-describing object.
"""

import re
from collections.abc import Iterable
from datetime import UTC, datetime
from functools import lru_cache
from itertools import pairwise
from typing import Annotated, Any, Literal, Self, get_args
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import (
    AfterValidator,
    AliasChoices,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationInfo,
    computed_field,
    field_validator,
    model_validator,
)

# Sorted (ruff RUF022) rather than grouped: the five canonical domain models, the tool result
# envelopes each tool returns, and the shared vocabulary are already grouped by section below.
__all__ = [
    "BLOCK_MARKERS",
    "DEAD_JOB_MARKERS",
    "DEFAULT_MAX_AGE_DAYS",
    "SKILL_ALIASES",
    "SOURCE_STATUS_VALUES",
    "FindJobsResult",
    "FitScore",
    "JobPosting",
    "JobRankingResult",
    "JobSearchResult",
    "PostedAtBasis",
    "RankedJob",
    "RemotePreference",
    "ResumeParseResult",
    "ResumeProfile",
    "SeniorityBand",
    "SourceHealth",
    "SourceHealthResult",
    "SourceStatus",
    "TailoringReport",
    "VerificationFailure",
    "VerificationOutcome",
    "VerificationReport",
    "VerificationResult",
    "normalize_skill",
    "normalize_skills",
    "parse_posted_at",
]

# --------------------------------------------------------------------------------------
# Shared vocabulary
# --------------------------------------------------------------------------------------

DEFAULT_MAX_AGE_DAYS = 14
"""Default recency window. One number shared by rank.py, the server and the tests."""

BLOCK_MARKERS: tuple[str, ...] = (
    "you have been blocked",
    "403",
    "cf-error",
    "Just a moment",
    "captcha",
    "Attention Required",
    "Access Denied",
    "enable JavaScript",
)
"""Exact block-marker vocabulary measured in PORTAL-RECON.md.

Exported from here so the verifier and the model cannot drift apart: a marker that is not
in this tuple is rejected by ``VerificationResult``, which is how a verifier that invented
its own weaker signal gets caught.
"""

DEAD_JOB_MARKERS: tuple[str, ...] = (
    "position filled",
    "position has been filled",
    "this position has been filled",
    "job filled",
    "this job has been filled",
    "position expired",
    "job expired",
    "listing expired",
    "this position is expired",
    "position closed",
    "job closed",
    "this position is closed",
    "no longer accepting applications",
    "no longer accepting candidates",
    "applications closed",
    "recruitment closed",
    "hiring closed",
    "this role has been filled",
    "this role is filled",
    "position withdrawn",
    "job withdrawn",
    "requisition closed",
    "requisition filled",
    "application deadline passed",
    "closed for applications",
    "position is no longer available",
    "job is no longer available",
    "this job is no longer available",
    "this listing has expired",
)
"""Dead-job markers indicating a position is no longer available.

Exported from here so the verifier and the model cannot drift apart. When any of these
phrases appear in the listing or application page, the job is marked as not live.
"""

SourceStatus = Literal[
    "ok", "empty", "partial", "needs_login", "blocked", "unavailable", "error"
]
"""Read state of one portal.

``ok``       — read successfully, ``posting_count`` postings came back.
``empty``    — read successfully, the query genuinely matched nothing (not a failure, but
               never reported as ``ok`` either, so "0 hits" stays distinguishable).
``partial``  — one or more reads failed; any postings recovered are still returned.
``needs_login`` / ``blocked`` / ``unavailable`` / ``error`` — could not look; ``reason`` says why.
"""

SOURCE_STATUS_VALUES: tuple[str, ...] = get_args(SourceStatus)
"""Runtime list of the allowed ``SourceHealth.status`` values."""

PostedAtBasis = Literal["source_reported", "derived_from_relative_text", "unknown"]
"""Where ``posted_at`` came from: the portal's own date field, a relative "Posted 3 days ago"
string anchored to the fetch time, or nothing at all."""

SeniorityBand = Literal[
    "intern", "early_career", "mid", "senior", "lead", "principal", "unknown"
]

RemotePreference = Literal["remote", "hybrid", "onsite", "flexible", "unknown"]

VerificationFailure = Literal[
    "none",
    "block_marker",
    "blocked_status",
    "missing_tokens",
    "insufficient_evidence",
    "unreachable",
    "error",
    "invalid_url",
    "http_not_found",
    "dead_job_marker",
    "apply_page_failed",
    "apply_page_dead_job",
]
"""Why a listing is not live. ``none`` is only valid together with ``is_live=True``."""

VerificationOutcome = Literal[
    "live", "dead", "blocked", "unreachable", "insufficient_evidence"
]

SKILL_ALIASES: dict[str, str] = {
    # Keys are lower-cased and stripped of spaces/punctuation (see normalize_skill), because
    # the same skill arrives as "Jpa", "JPA", "hibernate", "Spring Boot" and "springboot"
    # from different portals. Shared by resume.py, the adapters and rank.py so their skill
    # vocabularies cannot diverge. Extend as fixtures demand.
    "java": "Java",
    "javase": "Java",
    "corejava": "Java",
    "spring": "Spring",
    "springboot": "Spring Boot",
    "springmvc": "Spring MVC",
    "springbatch": "Spring Batch",
    "springcloud": "Spring Cloud",
    "springsecurity": "Spring Security",
    "springdatajpa": "Spring Data JPA",
    "javaspringboot": "Spring Boot",
    "javaspring": "Spring Boot",
    "javadevelopment": "Java",
    "javadeveloper": "Java",
    "javafullstack": "Java",
    "j2ee": "J2EE",
    "j2eedevelopment": "J2EE",
    "hibernate": "JPA",
    "jpa": "JPA",
    "hibernatejpa": "JPA",
    "jpahibernate": "JPA",
    "postgres": "PostgreSQL",
    "postgresql": "PostgreSQL",
    "psql": "PostgreSQL",
    "mysql": "MySQL",
    "mariadb": "MariaDB",
    "mongodb": "MongoDB",
    "mongo": "MongoDB",
    "redis": "Redis",
    "docker": "Docker",
    "kubernetes": "Kubernetes",
    "k8s": "Kubernetes",
    "rust": "Rust",
    "go": "Go",
    "golang": "Go",
    "python": "Python",
    "javascript": "JavaScript",
    "js": "JavaScript",
    "typescript": "TypeScript",
    "ts": "TypeScript",
    "nodejs": "Node.js",
    "node": "Node.js",
    "react": "React",
    "reactjs": "React",
    "microservice": "Microservices",
    "microservices": "Microservices",
    "rest": "REST API",
    "restful": "REST API",
    "restapi": "REST API",
    "restfulapi": "REST API",
    "kafka": "Kafka",
    "rabbitmq": "RabbitMQ",
    "elasticsearch": "Elasticsearch",
    "sql": "SQL",
    "html": "HTML",
    "css": "CSS",
    "git": "Git",
    "github": "GitHub",
    "gitlab": "GitLab",
    "maven": "Maven",
    "gradle": "Gradle",
    "jenkins": "Jenkins",
    "junit": "JUnit",
    "linux": "Linux",
    "aws": "AWS",
    "azure": "Azure",
    "gcp": "GCP",
    "csharp": "C#",
    "cpp": "C++",
}

_UNKNOWN_DATE_TOKENS = frozenset(
    {
        "",
        "-",
        "--",
        "n/a",
        "na",
        "none",
        "null",
        "unknown",
        "not specified",
        "not available",
    }
)
_PLACEHOLDER_BEFORE_YEAR = 1980
"""Anything before this year is a portal placeholder (0001-01-01, 1970-01-01), not a posting date."""

_EPOCH_MILLISECONDS_OVER = 100_000_000_000
"""Values above this are unix milliseconds (himalayas/arbeitnow are seconds: ~1.79e9)."""

_TRACKING_QUERY_KEYS = frozenset(
    {
        "fbclid",
        "gclid",
        "ref",
        "referrer",
        "source",
        "utm_campaign",
        "utm_content",
        "utm_medium",
        "utm_source",
        "utm_term",
    }
)

_SKILL_KEY_PATTERN = re.compile(r"[^a-z0-9+#]+")

# --------------------------------------------------------------------------------------
# Pure coercion helpers (no I/O, no globals mutated — safe to unit-test in isolation)
# --------------------------------------------------------------------------------------


def now_utc() -> datetime:
    """Current time as an aware UTC datetime (so age arithmetic never mixes naive/aware)."""
    return datetime.now(UTC)


def to_utc(value: datetime) -> datetime:
    """Force a datetime into UTC; naive values are read as UTC (remotive reports naive ISO)."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def parse_posted_at(raw: Any) -> datetime | None:
    """Coerce a portal date value to an aware UTC datetime, or ``None`` when unusable.

    Accepts ISO-8601 strings (remotive ``publication_date``, jobicy/remoteok ``date``, Exa
    ``published``), unix seconds (arbeitnow ``created_at``, himalayas ``pubDate``) and unix
    milliseconds. Portal sentinels ("N/A", "", 0, 1970-01-01) return ``None``: an undated
    listing must stay undated rather than receive a fabricated placeholder date.
    """
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, datetime):
        return to_utc(raw)
    if isinstance(raw, (int, float)):
        return _from_epoch(float(raw))
    if isinstance(raw, str):
        text = raw.strip()
        if text.lower() in _UNKNOWN_DATE_TOKENS:
            return None
        return _from_epoch(float(text)) if text.isdigit() else _from_iso(text)
    return None


def _from_iso(text: str) -> datetime | None:
    """Parse an ISO-8601 date or datetime string; ``None`` when it is not one.

    ``datetime.fromisoformat`` accepts ``Z`` and date-only forms 3.11+, so portal values like
    Exa's ``2026-10-15T12:12:46.000Z`` need no rewriting.
    """
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.year < _PLACEHOLDER_BEFORE_YEAR:
        return None
    return to_utc(parsed)


def _from_epoch(value: float) -> datetime | None:
    """Convert unix seconds/milliseconds to UTC; ``None`` for placeholder epochs."""
    seconds = value / 1000.0 if value > _EPOCH_MILLISECONDS_OVER else value
    try:
        parsed = datetime.fromtimestamp(seconds, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None
    return None if parsed.year < _PLACEHOLDER_BEFORE_YEAR else parsed


def coerce_optional_text(raw: Any) -> str | None:
    """Normalise a free-text field; lists join with "; ", blanks and structs become ``None``.

    Never invents text: a dict (logo objects, nested payloads) yields ``None``.
    """
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, str):
        return raw.strip() or None
    if isinstance(raw, (list, tuple, set)):
        texts = (_coerce_scalar_text(item) for item in raw)
        joined = "; ".join(text for text in texts if text is not None)
        return joined or None
    return None


def _coerce_scalar_text(item: Any) -> str | None:
    """Text for one member of a list-valued portal field (himalayas ``seniority`` etc.)."""
    if isinstance(item, bool) or item is None:
        return None
    if isinstance(item, str):
        return item.strip() or None
    if isinstance(item, (int, float)):
        return str(item)
    return None


def coerce_str_list(raw: Any) -> list[str]:
    """Coerce a str/None/list portal field into a list of non-blank strings.

    Portal shape varies wildly for the same concept (remotive ``tags: []``, arbeitnow
    ``location: ""``, himalayas ``locationRestrictions: []``, jobicy ``jobType: []``).
    """
    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        texts = (_coerce_scalar_text(item) for item in raw)
        return [text for text in texts if text is not None]
    text = coerce_optional_text(raw)
    return [] if text is None else [text]


def coerce_optional_float(raw: Any) -> float | None:
    """Numeric coercion that never fabricates: unparseable values become ``None``."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    if isinstance(raw, str):
        try:
            return float(raw.strip().replace(",", ""))
        except ValueError:
            return None
    return None


def coerce_optional_int(raw: Any) -> int | None:
    """Integer view of a numeric portal field; ``None`` when it is not a number."""
    value = coerce_optional_float(raw)
    return None if value is None else int(value)


def coerce_optional_id(raw: Any) -> str | None:
    """Portal ids are ints on remotive/jobicy and strings on remoteok — normalise to ``str``."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return str(raw)
    if isinstance(raw, float):
        return str(int(raw)) if raw.is_integer() else str(raw)
    return coerce_optional_text(raw)


def normalize_skill(raw: str) -> str:
    """Map one raw skill token onto this project's canonical spelling.

    "Jpa", "hibernate" and "HIBERNATE" all become "JPA"; "springboot" and "Spring Boot"
    both become "Spring Boot". Unknown tokens keep their trimmed original spelling.
    """
    text = raw.strip()
    return SKILL_ALIASES.get(_SKILL_KEY_PATTERN.sub("", text.lower()), text)


def normalize_skills(raw: Iterable[str]) -> list[str]:
    """Normalise, de-duplicate and sort skill tokens so comparisons are deterministic."""
    return sorted({normalize_skill(item) for item in raw if item and item.strip()})


# --------------------------------------------------------------------------------------
# Field types: the coercion rules live in one place instead of in every field definition
# --------------------------------------------------------------------------------------

PostedAt = Annotated[datetime | None, BeforeValidator(parse_posted_at)]
"""Portal date value → aware UTC datetime, or ``None`` when the portal gave no usable date."""

UtcDatetime = Annotated[datetime, AfterValidator(to_utc)]
"""Timestamp that must always be comparable: offset-naive input is read as UTC."""

NonBlankStr = Annotated[str, Field(min_length=1)]
"""Required text; whitespace-only is rejected (str_strip_whitespace runs before this)."""

StrList = Annotated[list[str], BeforeValidator(coerce_str_list)]

OptionalFloat = Annotated[float | None, BeforeValidator(coerce_optional_float)]

OptionalInt = Annotated[int | None, BeforeValidator(coerce_optional_int)]

OptionalText = Annotated[str | None, BeforeValidator(coerce_optional_text)]

OptionalId = Annotated[str | None, BeforeValidator(coerce_optional_id)]


def require_http_url(value: str) -> str:
    """Require an absolute HTTP(S) URL without embedded credentials."""
    parts = urlsplit(value)
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.username is not None
        or re.search(r"[\s\\\x00-\x1f\x7f]", value)
    ):
        raise ValueError("expected an absolute HTTP(S) URL without credentials")
    _ = parts.port  # urlsplit validates the port when accessed.
    return value


HttpJobUrl = Annotated[NonBlankStr, AfterValidator(require_http_url)]


@lru_cache(maxsize=16384)
def _canonicalize_url_cached(url: str) -> str:
    return _canonicalize_url_uncached(url)


def _canonicalize_url_uncached(url: str) -> str:
    parts = urlsplit(url)
    if not parts.netloc:
        return url.rstrip("/")
    kept = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=False)
        if key.lower() not in _TRACKING_QUERY_KEYS
    ]
    path = parts.path.rstrip("/") or "/"
    query = urlencode(kept)
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, query, ""))


def canonicalize_url(url: str) -> str:
    """Drop fragment, tracking parameters and trailing slash so duplicates compare equal.

    Shared by the de-duplication in server.py and the cache key in store.py. Never raises: a
    URL that cannot be parsed is returned with only its trailing slash removed.
    """
    if len(url) <= 2048:
        return _canonicalize_url_cached(url)
    return _canonicalize_url_uncached(url)


def urls_equal_canonical(a: str | None, b: str | None) -> bool:
    """Return True when two URLs match after scheme/host lowercasing and tracking-param strip."""
    if not a or not b:
        return False
    return canonicalize_url(a) == canonicalize_url(b)


def has_distinct_apply_url(job: "JobPosting") -> bool:
    """Return True only when ``job.apply_url`` differs canonically from ``job.url``."""
    return bool(job.apply_url) and not urls_equal_canonical(job.apply_url, job.url)


# --------------------------------------------------------------------------------------
# Bases
# --------------------------------------------------------------------------------------


class DomainModel(BaseModel):
    """Base for every model in this module.

    ``extra="ignore"`` is deliberate: adapters validate *raw* portal payloads whose fields
    change without notice, so an unknown key must not break a fetch.
    ``frozen=True`` keeps the pipeline value-oriented — derive a new model with
    ``model_copy(update=...)`` instead of mutating data other modules may hold.
    ``populate_by_name=True`` lets both the field name and the measured portal alias work.
    """

    model_config = ConfigDict(
        populate_by_name=True,
        extra="ignore",
        str_strip_whitespace=True,
        frozen=True,
    )


class ToolResult(DomainModel):
    """Envelope every MCP tool returns, so a failure is a value instead of a bare error.

    ``extra="ignore"`` rather than ``"forbid"``: the derived counts below are computed fields,
    so they appear in every serialized result, and ``Result.model_validate(result.model_dump())``
    must keep working (store.py round-trips models through JSON). Required fields still fail
    fast, which is where a typo actually hurts.
    """

    success: bool = Field(
        default=True, description="False when the tool could not do its job."
    )
    error: str | None = Field(
        default=None, description="Why it failed; required when success is false."
    )
    notes: list[str] = Field(
        default_factory=list, description="Human-readable caveats and method notes."
    )
    generated_at: UtcDatetime = Field(
        default_factory=now_utc, description="When this result was produced (UTC)."
    )

    @model_validator(mode="after")
    def _success_and_error_agree(self) -> Self:
        """Never report success and a failure at once, and never fail silently."""
        if self.success and self.error is not None:
            raise ValueError("success=True cannot carry an error")
        if not self.success and not (self.error or "").strip():
            raise ValueError("success=False requires a non-empty error explaining why")
        return self


# --------------------------------------------------------------------------------------
# Portal field aliases — the measured names from docs/PORTAL-RECON.md
#
# Hoisted out of the class bodies so each portal's spelling is stated exactly once, and so a
# field line stays short enough to read. Aliases are tried in order, e.g. remoteok has both
# ``url`` and ``apply_url`` while himalayas only has ``applicationLink``.
# --------------------------------------------------------------------------------------

_ID = AliasChoices("source_id", "id", "guid", "slug")
_TITLE = AliasChoices("title", "position", "jobTitle")
_COMP = AliasChoices("company", "company_name", "companyName")
_LISTING_KEYS = ("url", "listing_url", "listingUrl")
_LEGACY_APPLICATION_KEYS = ("applicationLink", "application_link")
_LISTING_URL = AliasChoices(*_LISTING_KEYS, *_LEGACY_APPLICATION_KEYS)
_APPLY_URL = AliasChoices(
    "apply_url",
    "applyUrl",
    "apply_link",
    "applyLink",
    "application_url",
    "applicationUrl",
)
_DATE = AliasChoices(
    "posted_at",
    "publication_date",
    "created_at",
    "pubDate",
    "date",
    "epoch",
    "published",
    "pub",
)
_DESC = AliasChoices("description", "jobDescription", "jobExcerpt", "excerpt")
_TYPES = AliasChoices(
    "employment_types", "job_types", "jobType", "employmentType", "job_type"
)
_SENIOR = AliasChoices("seniority_levels", "seniority", "jobLevel", "job_level")
_LOC = AliasChoices(
    "locations",
    "locationRestrictions",
    "location",
    "candidate_required_location",
    "jobGeo",
)
_TZ = AliasChoices("timezone_restrictions", "timezoneRestrictions")
_SKILLS = AliasChoices("skill_hints", "skills", "skill_tags")
_CATS = AliasChoices("categories", "category", "jobIndustry", "parentCategories")
_EXP = AliasChoices("raw_experience_text", "exp", "experience", "experience_text")
_REMOTE = AliasChoices("is_remote", "remote")
_SAL_MIN = AliasChoices("salary_min", "salaryMin", "minSalary")
_SAL_MAX = AliasChoices("salary_max", "salaryMax", "maxSalary")
_SAL_CUR = AliasChoices("salary_currency", "salaryCurrency", "currency")
_SAL_PER = AliasChoices("salary_period", "salaryPeriod")
_SAL_TEXT = AliasChoices("salary_text", "salary")


# --------------------------------------------------------------------------------------
# Canonical domain models
# --------------------------------------------------------------------------------------


class JobPosting(DomainModel):
    """One job listing, normalised across every portal's field naming.

    Alias names are the *measured* ones from docs/PORTAL-RECON.md, so
    ``JobPosting.model_validate(raw_api_entry)`` works directly against remotive, arbeitnow,
    jobicy, remoteok and himalayas payloads without an adapter remapping every key.
    ``company`` is None when the source does not state one (Exa leaders only put it inside the
    title, and a title is not evidence) — never inferred. ``min_years_experience`` /
    ``max_years_experience`` / ``raw_experience_text`` hold the band parsed from the *body*,
    because a title implies the wrong seniority in both directions.
    """

    source: NonBlankStr = Field(description="Portal id, e.g. 'remotive'.")
    source_id: OptionalId = Field(default=None, validation_alias=_ID)
    title: NonBlankStr = Field(validation_alias=_TITLE)
    company: OptionalText = Field(default=None, validation_alias=_COMP)
    url: HttpJobUrl = Field(validation_alias=_LISTING_URL)
    apply_url: HttpJobUrl | None = Field(
        default=None,
        validation_alias=_APPLY_URL,
        description="Separate application URL if provided or found on the listing page.",
    )
    posted_at: PostedAt = Field(
        default=None,
        validation_alias=_DATE,
        description="ISO-8601 UTC posting time, or null when the portal gave no usable date.",
    )
    posted_at_basis: PostedAtBasis = Field(
        default="unknown",
        description="Provenance of posted_at; 'derived_from_relative_text' for 'Posted N days ago'.",
    )
    raw_posted_text: OptionalText = Field(default=None)
    description: OptionalText = Field(
        default=None,
        validation_alias=_DESC,
        description="Body text; the experience band is parsed from here, never from the title.",
    )
    employment_types: StrList = Field(default_factory=list, validation_alias=_TYPES)
    seniority_levels: StrList = Field(default_factory=list, validation_alias=_SENIOR)
    locations: StrList = Field(default_factory=list, validation_alias=_LOC)
    timezone_restrictions: StrList = Field(default_factory=list, validation_alias=_TZ)
    tags: StrList = Field(default_factory=list)
    skill_hints: StrList = Field(default_factory=list, validation_alias=_SKILLS)
    categories: StrList = Field(default_factory=list, validation_alias=_CATS)
    min_years_experience: OptionalFloat = Field(default=None)
    max_years_experience: OptionalFloat = Field(default=None)
    raw_experience_text: OptionalText = Field(default=None, validation_alias=_EXP)
    is_remote: bool | None = Field(default=None, validation_alias=_REMOTE)
    salary_min: OptionalFloat = Field(default=None, validation_alias=_SAL_MIN)
    salary_max: OptionalFloat = Field(default=None, validation_alias=_SAL_MAX)
    alternate_sources: StrList = Field(default_factory=list)
    duplicate_urls: StrList = Field(default_factory=list)
    salary_currency: OptionalText = Field(default=None, validation_alias=_SAL_CUR)
    salary_period: OptionalText = Field(default=None, validation_alias=_SAL_PER)
    salary_text: OptionalText = Field(default=None, validation_alias=_SAL_TEXT)

    @model_validator(mode="before")
    @classmethod
    def _route_legacy_application_link(cls, data: Any) -> Any:
        if (
            isinstance(data, dict)
            and any(key in data for key in _LISTING_KEYS)
            and not any(key in data for key in _APPLY_URL.choices)
        ):
            for key in _LEGACY_APPLICATION_KEYS:
                if key in data:
                    return {**data, "apply_url": data[key]}
        return data

    @field_validator("apply_url", mode="before")
    @classmethod
    def _blank_apply_url_is_missing(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @model_validator(mode="after")
    def _experience_band_is_ordered(self) -> Self:
        """A band whose minimum exceeds its maximum was misparsed from the body text."""
        low, high = self.min_years_experience, self.max_years_experience
        if low is not None and high is not None and low > high:
            raise ValueError(
                "min_years_experience must not exceed max_years_experience"
            )
        return self

    @property
    def has_posted_at(self) -> bool:
        """True only when the portal actually reported a usable date."""
        return self.posted_at is not None

    @property
    def is_undated(self) -> bool:
        """An undated listing may be shown, but never as "latest" (see rank.py)."""
        return self.posted_at is None

    @property
    def canonical_url(self) -> str:
        """Dedup and cache key: tracking params, fragment and trailing slash removed."""
        return canonicalize_url(self.url)

    @property
    def description_snippet(self) -> OptionalText:
        """Truncated description for compact responses (max 300 chars)."""
        if self.description is None:
            return None
        desc = self.description.strip()
        if len(desc) <= 300:
            return desc
        return desc[:297] + "..."


RetrievalMode = Literal["lexical", "semantic", "hybrid"]
EmploymentType = Literal["internship", "full-time", "part-time", "contract"]


class SearchConstraints(BaseModel):
    model_config = ConfigDict(extra="forbid")

    location: str | None = Field(default=None, max_length=120)
    employment_type: EmploymentType | None = None
    remote_only: bool = False


class ResumeProfile(DomainModel):
    """The candidate profile extracted from a resume document.

    Deliberately carries no contact details (email/phone): the profile is written to cache
    files and returned as MCP structured output, and security-patterns.md forbids spreading
    personal data beyond what the task needs.
    """

    titles: StrList = Field(
        default_factory=list, description="Job titles the candidate has held."
    )
    skills: StrList = Field(
        default_factory=list, description="Normalised skills (see normalize_skill)."
    )
    core_skills: StrList = Field(
        default_factory=list,
        description="Subset of `skills` rank.py treats as must-have; the rest of `skills` are nice-to-have.",
    )
    years_experience: Annotated[float, Field(ge=0.0, le=80.0)] | None = Field(
        default=None
    )
    seniority_band: SeniorityBand = Field(
        default="unknown", description="Derived from document text, not titles."
    )
    seniority_raw: OptionalText = Field(
        default=None, description="The seniority wording the resume used."
    )
    locations: StrList = Field(default_factory=list)
    remote_preference: RemotePreference = Field(default="unknown")
    education: StrList = Field(default_factory=list)
    certifications: StrList = Field(default_factory=list)
    content_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = Field(
        default=None,
        description="SHA-256 of the resume file; the cache key under ~/.cache/career-scout/.",
    )

    @property
    def is_usable(self) -> bool:
        """A profile with no skills cannot rank anything, so callers must check this."""
        return bool(self.skills)


class RankingBreakdown(DomainModel):
    """Structured per-component explanation for a FitScore."""

    skill_score: Annotated[float, Field(ge=0.0, le=100.0)]
    experience_score: Annotated[float, Field(ge=0.0, le=100.0)]
    location_score: Annotated[float, Field(ge=0.0, le=100.0)]
    recency_score: Annotated[float, Field(ge=0.0, le=100.0)] | None = None
    matched_skills: StrList = Field(default_factory=list)
    missing_skills: StrList = Field(default_factory=list)
    skill_note: str = ""
    experience_note: str = ""
    location_note: str = ""
    recency_note: str = ""
    eligibility: Literal["eligible", "incompatible", "unknown"] = "eligible"
    eligibility_reasons: StrList = Field(default_factory=list)


class FitScore(DomainModel):
    """Relevance of one posting to one profile, carrying its own explanation.

    ``exp_band_ok`` and ``why`` are required: a shortlist entry the user cannot justify is a
    bug, and an experience-band violation must be visible rather than averaged away.
    """

    score: Annotated[float, Field(ge=0.0, le=100.0)] = Field(
        description="Combined relevance, 0–100."
    )
    skill_score: Annotated[float, Field(ge=0.0, le=100.0)] | None = None
    experience_score: Annotated[float, Field(ge=0.0, le=100.0)] | None = None
    location_score: Annotated[float, Field(ge=0.0, le=100.0)] | None = None
    recency_score: Annotated[float, Field(ge=0.0, le=100.0)] | None = None
    matched_skills: StrList = Field(default_factory=list)
    missing_skills: StrList = Field(default_factory=list)
    exp_band_ok: bool = Field(
        description="False when the posting's parsed band excludes the candidate."
    )
    posted_age_days: Annotated[float, Field(ge=0.0)] | None = Field(
        default=None, description="Age in days, or null when the listing is undated."
    )
    why: NonBlankStr = Field(
        description="One human-readable sentence explaining the score."
    )
    eligibility: Literal["eligible", "incompatible", "unknown"] = Field(
        default="eligible",
        description="Explicit eligibility verdict: eligible, incompatible, or unknown.",
    )
    eligibility_reasons: StrList = Field(
        default_factory=list,
        description="Reasons for eligibility incompatibility or uncertainty.",
    )
    breakdown: RankingBreakdown | None = Field(
        default=None,
        description="Optional structured per-component ranking breakdown.",
    )

    @model_validator(mode="after")
    def _score_is_explainable(self) -> Self:
        """Enforce the two invariants that make a score trustworthy."""
        overlap = {skill.lower() for skill in self.matched_skills} & {
            skill.lower() for skill in self.missing_skills
        }
        if overlap:
            raise ValueError(
                f"skills cannot be both matched and missing: {sorted(overlap)}"
            )
        if self.posted_age_days is None and self.recency_score:
            raise ValueError(
                "an undated listing has no recency to score; leave recency_score None or 0"
            )
        return self


class SourceHealth(DomainModel):
    """Whether one portal could be read — and, when it could not, exactly why.

    ``reason`` is mandatory even for ``ok`` (where it records what was read), because an empty
    job list must never be the only evidence that a portal was consulted.
    """

    source: NonBlankStr = Field(description="Portal id, e.g. 'hirist'.")
    status: SourceStatus
    reason: NonBlankStr = Field(
        description="Exact, human-readable explanation; e.g. AUTH_REQUIRED exit 77."
    )
    endpoint: OptionalText = Field(
        default=None, description="URL or command that was attempted."
    )
    http_status: Annotated[int, Field(ge=100, le=599)] | None = Field(
        default=None,
        description="Diagnostic only — never a substitute for content verification.",
    )
    posting_count: Annotated[int, Field(ge=0)] = Field(default=0)
    checked_at: UtcDatetime = Field(default_factory=now_utc)
    elapsed_ms: Annotated[float, Field(ge=0.0)] | None = None
    retries: Annotated[int, Field(ge=0)] = Field(
        default=0, description="Bounded retries already spent."
    )

    @model_validator(mode="after")
    def _ok_is_not_an_error_page(self) -> Self:
        """Reporting 'ok' on a 4xx/5xx is exactly how a blocked portal used to look healthy."""
        if self.is_usable and self.http_status is not None and self.http_status >= 400:
            raise ValueError(
                f"status {self.status!r} contradicts HTTP {self.http_status}"
            )
        return self

    @property
    def is_usable(self) -> bool:
        """True when the portal answered and can be trusted as a source of listings."""
        return self.status in ("ok", "empty")

    @property
    def is_failure(self) -> bool:
        """True when we could not look — never silently equivalent to 'no jobs found'."""
        return not self.is_usable


class VerificationResult(DomainModel):
    """Content-marker liveness verdict for one listing URL.

    A successful HTTP response is not sufficient: liveness also requires matched job
    content and no block or closure marker.
    """

    url: NonBlankStr
    is_live: bool
    matched_tokens: StrList = Field(
        default_factory=list, description="Expected tokens found in the page text."
    )
    expected_tokens: StrList = Field(
        default_factory=list, description="Tokens that had to appear."
    )
    failure_kind: VerificationFailure = Field(default="none")
    block_marker: OptionalText = Field(
        default=None, description="The exact block marker found, if any."
    )
    dead_job_marker: OptionalText = Field(
        default=None,
        description="The exact dead-job marker found (position filled, expired, etc.), if any.",
    )
    http_status: Annotated[int, Field(ge=100, le=599)] | None = None
    text_length: Annotated[int, Field(ge=0)] | None = Field(
        default=None, description="Diagnostic only."
    )
    method: Literal[
        "content_markers",
        "scrapling",
        "content_markers + apply_page",
        "content_markers + scrapling_apply",
        "cache_hit",
    ] = Field(default="content_markers")
    checked_at: UtcDatetime = Field(default_factory=now_utc)
    note: OptionalText = None
    final_url: OptionalText = None
    checked_page: Literal["listing", "application"] = "listing"
    apply_url: HttpJobUrl | None = None
    listing_status: (
        Literal[
            "confirmed_live",
            "confirmed_closed",
            "blocked",
            "unreachable",
            "insufficient_evidence",
            "spa_content_unavailable",
        ]
        | None
    ) = None
    application_status: (
        Literal[
            "accessible",
            "login_required",
            "blocked",
            "unreachable",
            "closed",
            "unknown",
            "not_provided",
        ]
        | None
    ) = None
    job: JobPosting | None = Field(default=None, exclude=True, repr=False)

    @computed_field
    @property
    def outcome(self) -> VerificationOutcome:
        if self.is_live:
            return "live"
        if self.failure_kind in {
            "dead_job_marker",
            "apply_page_dead_job",
        }:
            return "dead"
        if self.failure_kind in {"block_marker", "blocked_status"}:
            return "blocked"
        if self.failure_kind in {
            "http_not_found",
            "unreachable",
            "error",
            "invalid_url",
            "apply_page_failed",
        }:
            return "unreachable"
        return "insufficient_evidence"

    @model_validator(mode="after")
    def _verdict_is_evidenced(self) -> Self:
        """The 8-dead-pages-as-LIVE bug cannot be represented by this model."""
        if self.is_live:
            if self.block_marker is not None:
                raise ValueError("a result carrying a block_marker cannot be live")
            if self.dead_job_marker is not None:
                raise ValueError("a result carrying a dead_job_marker cannot be live")
            if not self.matched_tokens:
                raise ValueError(
                    "is_live=True requires matched_tokens; content is the only liveness signal"
                )
            if self.failure_kind != "none":
                raise ValueError("is_live=True cannot carry a failure_kind")
            if self.http_status is not None and not 200 <= self.http_status < 300:
                raise ValueError(
                    "is_live=True requires a successful HTTP status when known"
                )
            return self
        if self.failure_kind == "none":
            raise ValueError("is_live=False requires a failure_kind")
        if (self.block_marker is not None) != (self.failure_kind == "block_marker"):
            raise ValueError("block_marker and its failure_kind must agree")
        if (self.dead_job_marker is not None) != (
            self.failure_kind in {"dead_job_marker", "apply_page_dead_job"}
        ):
            raise ValueError("dead_job_marker and its failure_kind must agree")
        if self.failure_kind == "http_not_found" and self.http_status not in {404, 410}:
            raise ValueError("http_not_found requires HTTP 404 or 410")
        return self

    @field_validator("block_marker")
    @classmethod
    def _marker_is_from_the_measured_vocabulary(cls, value: str | None) -> str | None:
        """A marker outside PORTAL-RECON.md's list means the rule drifted; fail loudly."""
        if value is None:
            return None
        if value.lower() not in {marker.lower() for marker in BLOCK_MARKERS}:
            raise ValueError(
                f"unknown block marker {value!r}; expected one of {list(BLOCK_MARKERS)}"
            )
        return value

    @field_validator("dead_job_marker")
    @classmethod
    def _dead_marker_is_from_the_measured_vocabulary(
        cls, value: str | None
    ) -> str | None:
        """A marker outside the measured vocabulary means the rule drifted; fail loudly."""
        if value is None:
            return None
        if value.lower() not in {marker.lower() for marker in DEAD_JOB_MARKERS}:
            raise ValueError(
                f"unknown dead job marker {value!r}; expected one of {list(DEAD_JOB_MARKERS)}"
            )
        return value


# --------------------------------------------------------------------------------------
# Tool result envelopes — every tool returns one of these, never a bare list
# --------------------------------------------------------------------------------------


class RankedJob(DomainModel):
    """A posting paired with the fit score explaining why it is in (or out of) the shortlist."""

    job: JobPosting
    fit: FitScore


class JobSearchResult(ToolResult):
    """Result of ``search_jobs``: dated postings plus the health of every portal that was asked."""

    query: NonBlankStr = Field(description="The search that was performed.")
    jobs: list[JobPosting] = Field(default_factory=list)
    source_health: list[SourceHealth] = Field(default_factory=list)
    max_age_days: Annotated[int, Field(ge=1)] | None = Field(
        default=DEFAULT_MAX_AGE_DAYS,
        description="Effective age limit; null means no limit.",
    )
    total_found: Annotated[int, Field(ge=0)] = Field(default=0)
    duplicates_collapsed: Annotated[int, Field(ge=0)] = Field(default=0)

    undated_count: Annotated[int, Field(ge=0)] = Field(
        default=0,
        validate_default=True,
        description="Postings with no known date, including in compact results.",
    )
    routing: dict[str, Any] | None = Field(
        default=None,
        description="Additive source routing and incremental discovery diagnostics.",
    )

    @field_validator("undated_count")
    @classmethod
    def _count_undated_jobs(cls, value: int, info: ValidationInfo) -> int:
        jobs = info.data.get("jobs")
        return sum(job.is_undated for job in jobs) if jobs else value

    @computed_field
    @property
    def failing_source_count(self) -> int:
        """Portals that could not be read; non-zero means the result is incomplete."""
        return sum(1 for health in self.source_health if health.is_failure)

    def compact(self) -> "JobSearchResult":
        """Keep the totals and source diagnostics; omit the full job list."""
        return self.model_copy(update={"jobs": []})


class JobRankingResult(ToolResult):
    """Result of ``rank_jobs``: an ordered shortlist plus the entries deliberately excluded."""

    ranked: list[RankedJob] = Field(default_factory=list)
    recommended: list[RankedJob] = Field(
        default_factory=list,
        description="Tier A: eligible, role-relevant, and above-threshold shortlist.",
    )
    review_required: list[RankedJob] = Field(
        default_factory=list,
        description="Tier B: role-relevant with unknown eligibility/incomplete evidence requiring review.",
    )
    excluded: list[RankedJob] = Field(
        default_factory=list,
        description="Tier C: out-of-band, incompatible, or below-threshold entries.",
    )
    max_age_days: Annotated[int, Field(ge=1)] = Field(default=DEFAULT_MAX_AGE_DAYS)

    @model_validator(mode="after")
    def _ranked_is_ordered(self) -> Self:
        """The output is a ranking, so a non-descending score sequence is a bug."""
        scores = [entry.fit.score for entry in self.ranked]
        if any(later > earlier for earlier, later in pairwise(scores)):
            raise ValueError("ranked entries must be sorted by descending fit score")
        return self

    @computed_field
    @property
    def ranked_count(self) -> int:
        return len(self.ranked)

    @computed_field
    @property
    def excluded_count(self) -> int:
        return len(self.excluded)

    def compact(self, limit: int) -> "JobRankingResult":
        """Return a compact version with limited ranked jobs and no excluded jobs."""
        return self.model_copy(update={"ranked": self.ranked[:limit], "excluded": []})


class ResumeParseResult(ToolResult):
    """Result of ``parse_resume``: the extracted profile plus how it was extracted."""

    resume_path: NonBlankStr
    profile: ResumeProfile | None = Field(
        default=None, description="Null only when success is false."
    )
    cached: bool = Field(
        default=False, description="True when served from ~/.cache/career-scout/."
    )
    markdown_chars: Annotated[int, Field(ge=0)] | None = Field(
        default=None,
        description="Size of the converted text; near-zero means a scanned/image-only PDF.",
    )
    extractor: NonBlankStr = Field(default="markitdown")
    warnings: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _success_implies_a_profile(self) -> Self:
        """'Parsed successfully but produced nothing' is the failure mode to forbid."""
        if self.success and self.profile is None:
            raise ValueError("success=True requires a parsed profile")
        return self


class SourceHealthResult(ToolResult):
    """Result of ``source_health``: one entry per portal, including the ones that refuse to talk."""

    sources: list[SourceHealth] = Field(default_factory=list)

    @computed_field
    @property
    def source_count(self) -> int:
        return len(self.sources)

    @computed_field
    @property
    def ok_count(self) -> int:
        """Portals that answered (`ok` or `empty`)."""
        return sum(1 for health in self.sources if health.is_usable)

    @computed_field
    @property
    def failing_count(self) -> int:
        """Portals with an incomplete or failed probe."""
        return sum(1 for health in self.sources if health.is_failure)

    @computed_field
    @property
    def partial_count(self) -> int:
        """Subset of failing_count that completed at least part of the request."""
        return sum(1 for health in self.sources if health.status == "partial")


class VerificationReport(ToolResult):
    """Result of ``verify_jobs``: one content-marker verdict per URL."""

    results: list[VerificationResult] = Field(default_factory=list)

    @computed_field
    @property
    def total_checked(self) -> int:
        return len(self.results)

    @computed_field
    @property
    def live_count(self) -> int:
        return sum(1 for result in self.results if result.is_live)

    @computed_field
    @property
    def not_live_count(self) -> int:
        return sum(1 for result in self.results if not result.is_live)

    @computed_field
    @property
    def blocked_count(self) -> int:
        return sum(result.outcome == "blocked" for result in self.results)

    @computed_field
    @property
    def dead_count(self) -> int:
        return sum(result.outcome == "dead" for result in self.results)

    @computed_field
    @property
    def unreachable_count(self) -> int:
        return sum(result.outcome == "unreachable" for result in self.results)

    @computed_field
    @property
    def insufficient_evidence_count(self) -> int:
        return sum(result.outcome == "insufficient_evidence" for result in self.results)


class FindJobsResult(ToolResult):
    """Result of ``find_jobs_for_resume``: the whole pipeline in one self-describing object.

    Each stage keeps its own envelope so a caller can see *where* the pipeline degraded —
    a failed resume parse is not the same as five blocked portals, and neither is "no jobs
    matched".
    """

    resume: ResumeParseResult
    search: JobSearchResult
    ranking: JobRankingResult | None = None
    verification: VerificationReport | None = None
    verification_budget: Annotated[int, Field(ge=0)] = 0
    age_filtered_after_verification: Annotated[int, Field(ge=0)] = 0
    unverified_candidate_count: Annotated[int, Field(ge=0)] = Field(
        default=0,
        description="Eligible candidates not checked after the shortlist filled or the budget ran out.",
    )

    @computed_field
    @property
    def shortlist_size(self) -> int:
        """Length of the ranked shortlist, or 0 when ranking never ran."""
        return len(self.ranking.ranked) if self.ranking is not None else 0

    def compact(self, limit: int) -> "FindJobsResult":
        """Omit raw search jobs and exclusions; retain confirmed jobs and verification."""
        return self.model_copy(
            update={
                "search": self.search.compact(),
                "ranking": self.ranking.compact(limit) if self.ranking else None,
            },
        )


# --------------------------------------------------------------------------------------
# Tailoring report
# --------------------------------------------------------------------------------------


class TailoringReport(ToolResult):
    """Result of ``tailor_resume_for_job``: a structured resume tailoring report."""

    matched_must_have: list[str] = Field(default_factory=list)
    missing_must_have: list[str] = Field(default_factory=list)
    missing_nice_to_have: list[str] = Field(default_factory=list)
    ats_keywords_to_inject: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _success_implies_data(self) -> Self:
        if (
            self.success
            and not self.matched_must_have
            and not self.missing_must_have
            and not self.missing_nice_to_have
            and not self.ats_keywords_to_inject
        ):
            # Allow empty report on success (e.g., perfect match with no gaps)
            return self
        if not self.success and not self.error:
            raise ValueError("success=False requires a non-empty error explaining why")
        return self


TailoringReport.model_rebuild()
