"""Jobicy remote-jobs adapter — the portal that speaks camelCase.

Measured (docs/PORTAL-RECON.md row 3 + tests/fixtures/api/jobicy.json, then re-probed
live 2026-10-18):

- ``GET https://jobicy.com/api/v2/remote-jobs?count=100`` needs no API key; ``count`` caps
  the result size. The saved fixture carries ``jobCount: 50`` → **50** entries (the recon
  row's "100" was the requested cap, not the observed count).
- Items arrive in ``jobs[]`` with camelCase keys. The rename to ``JobPosting``'s snake_case
  fields is stated exactly once below: ``JOBICY_TO_CANONICAL`` for straight renames and
  ``map_jobicy_entry`` for the three fields that need transformation.
- The API has no free-text search (measured: ``q=python`` → ``Unexpected parameter 'q'``);
  only ``count``, ``tag``, ``geo`` and a predefined ``industry`` slug are accepted as URL
  params, so ``query`` is matched client-side in :meth:`JobicyAdapter.fetch`.

Caller contract (server.py):

- ``fetch`` **raises** on transport/HTTP/payload failure; it never returns ``[]`` to mean
  "could not look". A returned empty list is a successful read with genuinely zero matches,
  which the caller reports as ``status="empty"``.
- ``health`` reports ``ok`` / ``empty`` / ``needs_login`` / ``blocked`` / ``unavailable`` /
  ``error``, each with the exact reason.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

import httpx

from career_scout.adapters.base import (
    DEFAULT_CLIENT_CONFIG,
    ClientConfig,
    JsonAdapterBase,
    RetryPolicy,
    create_http_client,
)
from career_scout.models import (
    JobPosting,
    SeniorityBand,
    SourceHealth,
    SourceStatus,
    coerce_optional_int,
    coerce_str_list,
    normalize_skills,
    now_utc,
    parse_posted_at,
)

SOURCE_ID = "jobicy"
API_URL = "https://jobicy.com/api/v2/remote-jobs"
DEFAULT_COUNT = 100  # The endpoint measured in PORTAL-RECON.md.
MAX_COUNT = 100  # Politeness ceiling: fetch never asks for more, whatever filters say.

# The only URL params Jobicy accepts besides `count` (measured: `q` and `category` are
# rejected outright with `Unexpected parameter ...`). Values pass through trimmed.
_PORTAL_PARAM_KEYS: tuple[str, ...] = ("tag", "geo", "industry")

# Jobicy camelCase -> JobPosting canonical snake_case, stated exactly once.
# Deliberately absent: jobIndustry (skills via normalize_skills), jobLevel (SeniorityBand),
# jobExcerpt (description fallback) — each needs transformation, see map_jobicy_entry.
JOBICY_TO_CANONICAL: dict[str, str] = {
    "id": "source_id",
    "jobTitle": "title",
    "companyName": "company",
    "url": "url",
    "pubDate": "posted_at",
    "jobDescription": "description",
    "jobType": "employment_types",
    "jobGeo": "locations",
    "salaryMin": "salary_min",
    "salaryMax": "salary_max",
    "salaryCurrency": "salary_currency",
    "salaryPeriod": "salary_period",
}

# Jobicy jobLevel wording -> models.SeniorityBand. Keys are lower-case with
# whitespace/hyphen runs collapsed ("Entry-Level" == "entry level"). Values with no
# clean counterpart (notably "Any": 13/50 fixture rows) are absent on purpose — an
# unmapped level yields no band rather than a guess, so rank.py never sees invented
# seniority. The exec tier (Jobicy "Director", its top level) maps to SeniorityBand's
# ceiling, "principal".
_JOB_LEVEL_TO_BAND: dict[str, SeniorityBand] = {
    "intern": "intern",
    "internship": "intern",
    "entry": "early_career",
    "entry level": "early_career",
    "junior": "early_career",
    "graduate": "early_career",
    "trainee": "early_career",
    "mid": "mid",
    "middle": "mid",
    "midweight": "mid",
    "intermediate": "mid",
    "senior": "senior",
    "lead": "lead",
    "tech lead": "lead",
    "principal": "principal",
    "exec": "principal",
    "executive": "principal",
    "director": "principal",
    "c level": "principal",
    "vp": "principal",
    "vice president": "principal",
}
_LEVEL_KEY_PATTERN = re.compile(r"[\s\-_]+")


def map_job_level(raw: Any) -> SeniorityBand | None:
    """Map one Jobicy ``jobLevel`` onto models.SeniorityBand; ``None`` when unmappable."""
    if not isinstance(raw, str):
        return None
    key = _LEVEL_KEY_PATTERN.sub(" ", raw.lower()).strip()
    return _JOB_LEVEL_TO_BAND.get(key)


def map_jobicy_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Translate one Jobicy camelCase entry into a JobPosting-validated payload.

    Pure: the rest of the pipeline only ever sees the canonical snake_case names above.
    Straight renames come from ``JOBICY_TO_CANONICAL``; the three transformed fields
    (skills, seniority, excerpt fallback) are stated explicitly below.
    """
    mapped: dict[str, Any] = {"source": SOURCE_ID}
    for source_key, canonical_key in JOBICY_TO_CANONICAL.items():
        if source_key in entry:
            mapped[canonical_key] = entry[source_key]

    # jobExcerpt is a shortened body: fallback only, never a rewrite of jobDescription.
    if not mapped.get("description"):
        mapped["description"] = entry.get("jobExcerpt")

    # jobIndustry[] -> skills, through the shared vocabulary so rank/resume compare equal.
    mapped["skill_hints"] = normalize_skills(coerce_str_list(entry.get("jobIndustry")))

    # jobLevel -> one SeniorityBand token, or no band at all when it doesn't map cleanly.
    band = map_job_level(entry.get("jobLevel"))
    mapped["seniority_levels"] = [band] if band else []

    # pubDate is the portal's own timestamp, so posted_at provenance is "source_reported"
    # — but only when the value actually parses; a blank pubDate stays "unknown".
    if parse_posted_at(mapped.get("posted_at")) is not None:
        mapped["posted_at_basis"] = "source_reported"

    # The endpoint only serves remote roles (it is /remote-jobs); every fixture row agrees.
    mapped["is_remote"] = True
    return mapped


def extract_jobs(payload: Any) -> list[dict[str, Any]]:
    """Pull ``jobs[]`` out of a decoded Jobicy body, or raise.

    A body that is not a job feed must fail loudly: silently returning ``[]`` would read
    as "zero matches" and hide a portal that could not be looked at.
    """
    if not isinstance(payload, dict):
        raise TypeError(
            f"Jobicy payload is {type(payload).__name__}, expected an object"
        )
    jobs = payload.get("jobs")
    if jobs is None:
        raise ValueError(
            f"Jobicy payload has no 'jobs' key (payload keys: {sorted(payload)})"
        )
    if not isinstance(jobs, list):
        raise TypeError(f"'jobs' is {type(jobs).__name__}, expected a list")
    return [item for item in jobs if isinstance(item, dict)]


def build_api_params(filters: dict[str, Any] | None) -> dict[str, Any]:
    """URL params for one fetch: measured passthroughs only, ``count`` bounded."""
    filters = filters or {}
    count = coerce_optional_int(filters.get("count")) or DEFAULT_COUNT
    params: dict[str, Any] = {"count": max(1, min(count, MAX_COUNT))}
    for key in _PORTAL_PARAM_KEYS:
        value = filters.get(key)
        if isinstance(value, str) and value.strip():
            params[key] = value.strip()
    return params


def matches_query(posting: JobPosting, query: str) -> bool:
    """True when every whitespace-separated query term appears in title/company/skills.

    Jobicy has no server-side keyword search (measured), so the match happens here.
    The description is deliberately excluded: 4 KB of HTML body text would make any
    common term match every posting.
    """
    terms = query.lower().split()
    haystack = " ".join(
        part
        for part in (posting.title, posting.company, " ".join(posting.skill_hints))
        if part
    ).lower()
    return all(term in haystack for term in terms)


def classify_http_status(code: int) -> tuple[SourceStatus, str]:
    """HTTP code -> SourceHealth status and exact reason (mirrors base.check_source_health)."""
    if code == 401:
        return "needs_login", f"Authentication required (HTTP {code})"
    if code == 403:
        return "blocked", f"Access forbidden (HTTP {code})"
    if code == 404:
        return "unavailable", f"Endpoint not found (HTTP {code})"
    if code >= 500:
        return "unavailable", f"Server error (HTTP {code})"
    return "error", f"Unexpected HTTP {code}"


class JobicyAdapter(JsonAdapterBase):
    """``GET /api/v2/remote-jobs`` → :class:`JobPosting`, with the camelCase mapping explicit.

    The httpx client and retry policy are constructor-injected — no globals, no singleton.
    When omitted, a fresh client/policy is built per instance from ``config`` (the DI
    pattern blessed by ``base.create_client_with_config``), so offline parsing in tests
    needs no network while production callers inject a shared client.
    """

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        retry_policy: RetryPolicy | None = None,
        config: ClientConfig = DEFAULT_CLIENT_CONFIG,
    ) -> None:
        resolved_client = client if client is not None else create_http_client(config)
        resolved_retry = (
            retry_policy if retry_policy is not None else RetryPolicy(config)
        )
        super().__init__(SOURCE_ID, resolved_client, retry_policy=resolved_retry)

    # -- JsonAdapterBase hooks ---------------------------------------------------

    def _build_request(
        self, query: str, filters: dict[str, Any] | None
    ) -> httpx.Request:
        # `query` is intentionally unused here: Jobicy rejects free-text params
        # (measured), so keyword matching happens in fetch() after normalisation.
        return self._client.build_request(
            "GET", API_URL, params=build_api_params(filters)
        )

    def _extract_items(self, response: httpx.Response) -> list[dict[str, Any]]:
        # Extraction includes the camelCase translation: everything downstream of this
        # hook (base's normalisation, tests, dedup) sees only canonical snake_case keys.
        return [map_jobicy_entry(item) for item in extract_jobs(response.json())]

    # -- PortalAdapter contract --------------------------------------------------

    async def fetch(
        self, query: str, filters: dict[str, Any] | None = None
    ) -> list[JobPosting]:
        """Search Jobicy. Raises on transport/HTTP/payload failure; ``[]`` means the
        read succeeded and the query genuinely matched nothing."""
        postings = await super().fetch(query, filters)
        if not query.strip():
            return postings
        return [posting for posting in postings if matches_query(posting, query)]

    async def health(self) -> SourceHealth:
        """``GET ?count=1`` probe: reaches the real payload path, never raises."""
        request = self._client.build_request("GET", API_URL, params={"count": 1})
        start = now_utc()

        async def _do_request() -> httpx.Response:
            return await self._client.send(request)

        try:
            response = await self._retry.execute_with_response(_do_request)
            response.raise_for_status()
            jobs = extract_jobs(response.json())
        except httpx.TimeoutException as exc:
            return self._health("unavailable", f"Request timeout: {exc}", start)
        except httpx.HTTPStatusError as exc:
            status, reason = classify_http_status(exc.response.status_code)
            return self._health(
                status, reason, start, http_status=exc.response.status_code
            )
        except httpx.HTTPError as exc:
            return self._health("unavailable", f"Network error: {exc}", start)
        except Exception as exc:  # noqa: BLE001 — health() reports errors, never raises
            return self._health("error", f"Unexpected error: {exc}", start)

        if not jobs:
            return self._health(
                "empty",
                "Feed reachable but returned zero jobs",
                start,
                http_status=response.status_code,
            )
        return self._health(
            "ok",
            f"GET ?count=1 returned {len(jobs)} job(s)",
            start,
            http_status=response.status_code,
            posting_count=len(jobs),
        )

    # -- offline path (fixtures/tests) --------------------------------------------

    def parse(self, payload: str) -> list[JobPosting]:
        """Parse a saved response body offline through the exact live mapping path.

        Builds a request-less ``httpx.Response`` so fixtures exercise the same
        ``_extract_items`` → ``_normalise_items`` chain a network fetch does.
        """
        response = httpx.Response(200, text=payload)
        return self._normalise_items(self._extract_items(response))

    # -- internals -----------------------------------------------------------------

    def _health(
        self,
        status: SourceStatus,
        reason: str,
        start: datetime,
        *,
        http_status: int | None = None,
        posting_count: int = 0,
    ) -> SourceHealth:
        return SourceHealth(
            source=self._source_id,
            status=status,
            reason=reason,
            endpoint=API_URL,
            http_status=http_status,
            posting_count=posting_count,
            elapsed_ms=(now_utc() - start).total_seconds() * 1000,
        )
