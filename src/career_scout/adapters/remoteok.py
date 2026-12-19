"""RemoteOK portal adapter — one unparameterised feed whose first element is a legal notice.

Measured from ``tests/fixtures/api/remoteok.json`` (captured from
``GET https://remoteok.com/api``, no auth key): a **bare JSON array** of 100 elements.
Element 0 is ``{"last_updated": ..., "legal": "API Terms of Service: ..."}`` —
RemoteOK's terms teaser, not a job. The measured discriminator: 99 of the 100 elements
carry a ``position`` field; the notice carries neither ``position`` nor ``url``.
Anything lacking those is skipped and *counted*, never shaped into a partial JobPosting.

Failure contract: ``fetch`` raises on network/HTTP/schema failures — it never returns
``[]`` to mean "could not look". ``health()`` converts the same failures into an
explicit ``SourceHealth`` (``unavailable`` / ``blocked`` / ``empty`` / ``error``)
carrying the exact reason.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, TypeGuard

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
    SourceHealth,
    SourceStatus,
    coerce_str_list,
    normalize_skills,
    now_utc,
)

SOURCE_ID = "remoteok"
ENDPOINT = "https://remoteok.com/api"


@dataclass(frozen=True, slots=True)
class ParseStats:
    """Counts from the latest parse, so health/result can report what was skipped."""

    total: int
    """Elements in the decoded payload."""

    job_entries: int
    """Elements shaped like jobs (non-blank ``position`` and ``url``)."""

    skipped: int
    """Non-job elements: the legal notice, non-dicts, or missing required fields."""

    produced: int
    """JobPostings after validation, description capping and dedup."""


def _has_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def is_job_entry(entry: object) -> TypeGuard[dict[str, Any]]:
    """True only for real job rows.

    ``position`` is the measured discriminator (the legal notice has none); ``url`` is
    required because a JobPosting without an absolute http(s) URL cannot exist and the
    notice has no real URL either.
    """
    return (
        isinstance(entry, dict)
        and _has_text(entry.get("position"))
        and _has_text(entry.get("url"))
    )


def split_job_entries(payload: object) -> tuple[list[dict[str, Any]], int]:
    """Split a decoded feed into ``(job rows, skipped count)``.

    Raises TypeError when the payload is not a bare array — a schema change must
    surface as an error, never masquerade as an empty "no jobs" result.
    """
    if not isinstance(payload, list):
        kind = type(payload).__name__
        raise TypeError(f"RemoteOK feed must be a bare JSON array, got {kind}")
    jobs = [entry for entry in payload if is_job_entry(entry)]
    return jobs, len(payload) - len(jobs)


def to_job_payload(entry: dict[str, Any], source_id: str) -> dict[str, Any]:
    """Project one RemoteOK row onto JobPosting's field names.

    ``tags[]`` joins the shared skill vocabulary via ``normalize_skills``; ``source`` is
    injected because JobPosting validates it *before* the base re-injects metadata; and
    an absolute ``date`` is declared as source-reported provenance.
    """
    payload = dict(entry)
    payload["source"] = source_id
    payload["skill_hints"] = normalize_skills(coerce_str_list(entry.get("tags")))
    if "date" in entry:
        payload["posted_at_basis"] = "source_reported"
    return payload


class RemoteOKAdapter(JsonAdapterBase):
    """``GET https://remoteok.com/api`` behind the common adapter contract.

    The endpoint accepts no query parameters, so ``query``/``filters`` are deliberately
    unused: the adapter returns the whole normalised feed and relevance filtering
    happens downstream in rank.py. Inject ``client``/``retry_policy`` in production
    (the server owns the client lifecycle); the default client exists only so that
    fixture-based ``parse()`` and a bare ``RemoteOKAdapter()`` work offline.
    """

    def __init__(
        self,
        source_id: str = SOURCE_ID,
        client: httpx.AsyncClient | None = None,
        *,
        retry_policy: RetryPolicy | None = None,
        config: ClientConfig | None = None,
    ) -> None:
        cfg = config or DEFAULT_CLIENT_CONFIG
        self._owns_client = client is None
        super().__init__(
            source_id,
            client if client is not None else create_http_client(cfg),
            retry_policy=retry_policy or RetryPolicy(cfg),
        )
        self._last_stats: ParseStats | None = None

    @property
    def last_stats(self) -> ParseStats | None:
        """Counts from the latest successful parse/fetch/health; None after a failure."""
        return self._last_stats

    # -- JsonAdapterBase hooks ---------------------------------------------------

    def _build_request(
        self, query: str, filters: dict[str, Any] | None
    ) -> httpx.Request:
        # One fixed URL: the feed exposes no search or pagination parameters.
        return self._client.build_request("GET", ENDPOINT)

    def _extract_items(self, response: httpx.Response) -> list[dict[str, Any]]:
        entries, skipped = split_job_entries(response.json())
        self._last_stats = ParseStats(
            total=len(entries) + skipped,
            job_entries=len(entries),
            skipped=skipped,
            produced=0,
        )
        return [to_job_payload(entry, self._source_id) for entry in entries]

    # -- PortalAdapter contract --------------------------------------------------

    async def fetch(
        self, query: str, filters: dict[str, Any] | None = None
    ) -> list[JobPosting]:
        """Return the whole feed normalised.

        Raises on network/HTTP/schema failure — an empty list always means the feed
        genuinely held no jobs (visible as ``last_stats.produced == 0``), never "could
        not look". Call ``health()`` when a status with a reason is needed.
        """
        try:
            postings = await super().fetch(query, filters)
        except Exception:
            self._last_stats = None  # stale counts must never describe a failed fetch
            raise
        if self._last_stats is not None:
            self._last_stats = replace(self._last_stats, produced=len(postings))
        return postings

    def parse(self, payload: str | bytes) -> list[JobPosting]:
        """Decode and normalise a saved feed offline — no network, no client use."""
        entries, skipped = split_job_entries(json.loads(payload))
        postings = self._normalise_items(
            to_job_payload(entry, self._source_id) for entry in entries
        )
        self._last_stats = ParseStats(
            total=len(entries) + skipped,
            job_entries=len(entries),
            skipped=skipped,
            produced=len(postings),
        )
        return postings

    async def health(self) -> SourceHealth:
        """GET the feed; report ok / empty / unavailable / blocked with the exact reason."""
        start = now_utc()

        async def _do_request() -> httpx.Response:
            return await self._client.get(ENDPOINT)

        try:
            response = await self._retry.execute_with_response(_do_request)
        except httpx.TimeoutException as exc:
            return self._make_health("unavailable", f"Request timeout: {exc}", start)
        except httpx.HTTPError as exc:
            return self._make_health("unavailable", f"Network error: {exc}", start)
        except Exception as exc:  # noqa: BLE001 — health reports failures, never raises
            return self._make_health("error", f"Unexpected error: {exc}", start)
        return self._health_from_response(response, start)

    async def aclose(self) -> None:
        """Close the internally-created client; a no-op when one was injected."""
        if self._owns_client:
            await self._client.aclose()

    # -- health helpers ----------------------------------------------------------

    def _health_from_response(
        self, response: httpx.Response, start: datetime
    ) -> SourceHealth:
        if response.status_code != 200:
            return self._http_health(response.status_code, start)
        return self._feed_health(response, start)

    def _http_health(self, code: int, start: datetime) -> SourceHealth:
        status: SourceStatus
        if code == 401:
            status, reason = "needs_login", f"Authentication required (HTTP {code})"
        elif code == 403:
            status, reason = "blocked", f"Access forbidden (HTTP {code})"
        elif code in (404, 410) or code >= 500:
            status, reason = "unavailable", f"Feed unreachable (HTTP {code})"
        else:
            status, reason = "error", f"Unexpected HTTP {code}"
        return self._make_health(status, reason, start, http_status=code)

    def _feed_health(self, response: httpx.Response, start: datetime) -> SourceHealth:
        try:
            entries, skipped = split_job_entries(response.json())
        except (ValueError, TypeError) as exc:  # invalid JSON body or non-array shape
            return self._make_health(
                "error", f"Unparseable feed: {exc}", start, http_status=200
            )
        total = len(entries) + skipped
        if not entries:
            return self._make_health(
                "empty",
                f"Feed returned {total} entries, 0 jobs ({skipped} skipped)",
                start,
                http_status=200,
            )
        postings = self._normalise_items(
            to_job_payload(entry, self._source_id) for entry in entries
        )
        self._last_stats = ParseStats(
            total=total,
            job_entries=len(entries),
            skipped=skipped,
            produced=len(postings),
        )
        if not postings:
            return self._make_health(
                "error",
                f"{len(entries)} job-shaped entries all failed validation or dedup",
                start,
                http_status=200,
            )
        return self._make_health(
            "ok",
            f"GET {ENDPOINT} returned {total} entries: {len(postings)} jobs, "
            f"{skipped} skipped (entry without 'position')",
            start,
            http_status=200,
            posting_count=len(postings),
        )

    def _make_health(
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
            endpoint=ENDPOINT,
            http_status=http_status,
            elapsed_ms=(now_utc() - start).total_seconds() * 1000,
            posting_count=posting_count,
        )
