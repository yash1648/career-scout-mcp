"""Explicit salary signal extraction and per-currency/period market aggregation."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from statistics import median
from typing import Any

from career_scout.models import JobPosting

_CURRENCY_SYMBOLS: dict[str, str] = {
    "$": "USD",
    "usd": "USD",
    "€": "EUR",
    "eur": "EUR",
    "£": "GBP",
    "gbp": "GBP",
    "₹": "INR",
    "inr": "INR",
    "rs": "INR",
    "rs.": "INR",
}

_LPA_RE = re.compile(
    r"(?:₹|inr|rs\.?)?\s*(\d+(?:\.\d+)?)\s*(?:(?:-|to|–)\s*(\d+(?:\.\d+)?))?\s*"
    r"(?:lpa|lakhs?\s*(?:per\s*annum|p\.?a\.?)?)\b",
    re.IGNORECASE,
)

_CURRENCY_RE = re.compile(
    r"(?P<cur>\$|€|£|₹|\b(?:USD|EUR|GBP|INR)\b)\s*"
    r"(?P<min>\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)(?P<min_k>k)?\s*"
    r"(?:(?:-|to|–)\s*(?:\$|€|£|₹|\b(?:USD|EUR|GBP|INR)\b)?\s*"
    r"(?P<max>\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)(?P<max_k>k)?)?"
    r"(?:\s*(?:/|per\s+)?(?P<period>hr|hour|hourly|mo|month|monthly|yr|year|annual|annually|annum))?",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class SalarySignal:
    min_amount: float
    max_amount: float
    currency: str
    period: str
    source: str


def _parse_num(raw: str, has_k: bool) -> float:
    val = float(raw.replace(",", ""))
    return val * 1000.0 if has_k else val


def _normalize_period(raw: str | None) -> str:
    if not raw:
        return "annual"
    low = raw.strip().lower()
    if low in ("hr", "hour", "hourly"):
        return "hourly"
    if low in ("mo", "month", "monthly"):
        return "monthly"
    return "annual"


def extract_salary_signal(job: JobPosting) -> SalarySignal | None:
    """Extract explicit salary signal from structured fields or JD text; never invent."""
    if job.salary_min is not None and job.salary_min > 0:
        lo = float(job.salary_min)
        hi = float(job.salary_max) if (job.salary_max and job.salary_max >= lo) else lo
        cur = (job.salary_currency or "USD").upper()
        period = _normalize_period(job.salary_period)
        return SalarySignal(lo, hi, cur, period, "structured")

    text = " ".join(part for part in (job.salary_text, job.description) if part)
    if not text:
        return None

    if m := _LPA_RE.search(text):
        lo = float(m.group(1)) * 100_000.0
        hi = float(m.group(2)) * 100_000.0 if m.group(2) else lo
        return SalarySignal(min(lo, hi), max(lo, hi), "INR", "annual", "text_lpa")

    for m in _CURRENCY_RE.finditer(text):
        cur_raw = m.group("cur").lower()
        cur = _CURRENCY_SYMBOLS.get(cur_raw, cur_raw.upper())
        lo = _parse_num(m.group("min"), bool(m.group("min_k")))
        hi = (
            _parse_num(m.group("max"), bool(m.group("max_k"))) if m.group("max") else lo
        )
        period = _normalize_period(m.group("period"))
        # Guard against implausible tiny numbers without hourly period (e.g. "$5 credit")
        if period == "annual" and lo < 1000.0:
            continue
        if period == "hourly" and lo < 5.0:
            continue
        return SalarySignal(min(lo, hi), max(lo, hi), cur, period, "text_currency")

    return None


def aggregate_salary_insights(jobs: Iterable[JobPosting]) -> dict[str, Any]:
    """Aggregate disclosed salaries per (currency, period) bucket with low-n guards."""
    buckets: dict[tuple[str, str], list[float]] = defaultdict(list)
    total = 0
    disclosed = 0

    for job in jobs:
        total += 1
        sig = extract_salary_signal(job)
        if sig is None:
            continue
        disclosed += 1
        midpoint = (sig.min_amount + sig.max_amount) / 2.0
        buckets[(sig.currency, sig.period)].append(midpoint)

    by_bucket: list[dict[str, Any]] = []
    for (currency, period), vals in sorted(buckets.items()):
        n = len(vals)
        low_n = n < 3
        by_bucket.append(
            {
                "currency": currency,
                "period": period,
                "n": n,
                "low_sample_size": low_n,
                "min": round(min(vals), 2),
                "median": None if low_n else round(float(median(vals)), 2),
                "max": round(max(vals), 2),
            }
        )

    return {
        "jobs_analyzed": total,
        "disclosed_count": disclosed,
        "undisclosed_count": total - disclosed,
        "buckets": by_bucket,
    }
