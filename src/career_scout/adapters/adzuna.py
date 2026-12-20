"""Optional Adzuna Job Search API adapter (disabled unless env credentials are set)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

import httpx
from pydantic import ValidationError

from career_scout.adapters.base import (
    PortalAdapter,
    PortalFetchError,
    RetryPolicy,
    classify_fetch_error,
    create_http_client,
)
from career_scout.models import JobPosting, SourceHealth, now_utc, parse_posted_at
from career_scout.verify import sanitize_external_text

SOURCE_ID = "adzuna"
DEFAULT_COUNTRY = "in"
_COUNTRY_CURRENCY: dict[str, str] = {
    "in": "INR",
    "us": "USD",
    "gb": "GBP",
    "de": "EUR",
    "fr": "EUR",
    "nl": "EUR",
    "ca": "CAD",
    "au": "AUD",
    "sg": "SGD",
}


class AdzunaAdapter(PortalAdapter):
    """Optional Adzuna API adapter gated by ``CAREER_SCOUT_ADZUNA_APP_ID`` / ``APP_KEY``."""

    source_id = SOURCE_ID

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        retry_policy: RetryPolicy | None = None,
    ) -> None:
        self._own_client = client is None
        self._client = client or create_http_client()
        self._retry = retry_policy or RetryPolicy()

    async def aclose(self) -> None:
        if self._own_client:
            await self._client.aclose()

    @staticmethod
    def _credentials() -> tuple[str, str] | None:
        app_id = os.environ.get("CAREER_SCOUT_ADZUNA_APP_ID", "").strip()
        app_key = os.environ.get("CAREER_SCOUT_ADZUNA_APP_KEY", "").strip()
        if not app_id or not app_key:
            return None
        return app_id, app_key

    @classmethod
    def is_configured(cls) -> bool:
        return cls._credentials() is not None

    async def fetch(
        self, query: str, filters: dict[str, Any] | None = None
    ) -> list[JobPosting]:
        creds = self._credentials()
        if creds is None:
            return []
        app_id, app_key = creds
        country = DEFAULT_COUNTRY
        if filters and isinstance(filters.get("country"), str):
            cand = filters["country"].strip().lower()
            if cand in _COUNTRY_CURRENCY:
                country = cand
        url = f"https://api.adzuna.com/v1/api/jobs/{country}/search/1"
        params: dict[str, Any] = {
            "app_id": app_id,
            "app_key": app_key,
            "results_per_page": 25,
            "what": query.strip() or "software engineer",
        }
        if (
            filters
            and isinstance(filters.get("location"), str)
            and filters["location"].strip()
        ):
            params["where"] = filters["location"].strip()

        resp = await self._retry.execute_with_response(
            lambda: self._client.get(url, params=params)
        )
        resp.raise_for_status()
        payload = resp.json()
        results = payload.get("results") if isinstance(payload, Mapping) else None
        if not isinstance(results, list):
            raise PortalFetchError("error", "Invalid Adzuna API payload")

        currency = _COUNTRY_CURRENCY.get(country, "USD")
        jobs: list[JobPosting] = []
        for item in results:
            if not isinstance(item, Mapping):
                continue
            title = str(item.get("title") or "").strip()
            job_url = str(item.get("redirect_url") or "").strip()
            if not title or not job_url:
                continue
            comp = item.get("company")
            company = (
                str(comp.get("display_name") or "").strip()
                if isinstance(comp, Mapping)
                else None
            ) or None
            loc = item.get("location")
            loc_str = (
                str(loc.get("display_name") or "").strip()
                if isinstance(loc, Mapping)
                else ""
            )
            posted_at = parse_posted_at(item.get("created"))
            s_min = item.get("salary_min")
            s_max = item.get("salary_max")
            try:
                jobs.append(
                    JobPosting(
                        source=SOURCE_ID,
                        source_id=str(item.get("id") or "") or None,
                        title=title,
                        company=company,
                        url=job_url,
                        locations=[loc_str] if loc_str else [],
                        posted_at=posted_at,
                        posted_at_basis="source_reported" if posted_at else "unknown",
                        raw_posted_text=str(item.get("created") or "") or None,
                        description=sanitize_external_text(
                            str(item.get("description") or "") or None, max_chars=4096
                        ),
                        salary_min=float(s_min)
                        if isinstance(s_min, (int, float))
                        else None,
                        salary_max=float(s_max)
                        if isinstance(s_max, (int, float))
                        else None,
                        salary_currency=currency
                        if isinstance(s_min, (int, float))
                        else None,
                        salary_period="annual"
                        if isinstance(s_min, (int, float))
                        else None,
                    )
                )
            except ValidationError:
                continue
        return jobs

    async def health(self) -> SourceHealth:
        start = now_utc()
        if self._credentials() is None:
            return SourceHealth(
                source=SOURCE_ID,
                status="unavailable",
                reason="Adzuna disabled (set CAREER_SCOUT_ADZUNA_APP_ID and CAREER_SCOUT_ADZUNA_APP_KEY)",
                elapsed_ms=(now_utc() - start).total_seconds() * 1000,
            )
        try:
            jobs = await self.fetch("software engineer")
            return SourceHealth(
                source=SOURCE_ID,
                status="ok" if jobs else "empty",
                reason=f"Adzuna returned {len(jobs)} posting(s)",
                posting_count=len(jobs),
                elapsed_ms=(now_utc() - start).total_seconds() * 1000,
            )
        except Exception as exc:  # noqa: BLE001
            failure = classify_fetch_error(exc)
            return SourceHealth(
                source=SOURCE_ID,
                status=failure.status,
                reason=failure.reason,
                http_status=failure.http_status,
                elapsed_ms=(now_utc() - start).total_seconds() * 1000,
            )
