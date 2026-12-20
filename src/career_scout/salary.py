"""Explicit salary signal extraction and per-currency/period market aggregation."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from statistics import median, quantiles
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
    r"(?:\s*(?:/\s*|per\s+)?(?P<period>hr|hour|hourly|mo|month|monthly|yr|year|annual|annually|annum))?",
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


def classify_compensation_type(job: JobPosting, sig: SalarySignal) -> str:
    """Keep internship stipends, contract rates, and full-time base compensation distinct."""
    title_low = job.title.lower()
    emp_low = " ".join(job.employment_types).lower()
    if (
        "intern" in title_low
        or "intern" in emp_low
        or "stipend" in (job.salary_text or "").lower()
    ):
        return "internship_stipend"
    if "contract" in title_low or "contract" in emp_low or sig.period == "hourly":
        return "contract_rate"
    return "full_time_base"


def _summarize_bucket(
    vals: list[float], *, currency: str, period: str, comp_type: str | None = None
) -> dict[str, Any]:
    n = len(vals)
    low_n = n < 3
    q1: float | None = None
    q3: float | None = None
    iqr: float | None = None
    if n >= 4:
        qs = quantiles(vals, n=4, method="inclusive")
        q1 = round(float(qs[0]), 2)
        q3 = round(float(qs[2]), 2)
        iqr = round(q3 - q1, 2)
    ann_factor = {"hourly": 2080.0, "monthly": 12.0, "annual": 1.0}[period]
    med = None if low_n else round(float(median(vals)), 2)
    entry: dict[str, Any] = {
        "currency": currency,
        "period": period,
        "n": n,
        "low_sample_size": low_n,
        "min": round(min(vals), 2),
        "q1": q1,
        "median": med,
        "q3": q3,
        "iqr": iqr,
        "max": round(max(vals), 2),
        "annualized_median": round(med * ann_factor, 2) if med is not None else None,
        "annualization_factor": ann_factor,
    }
    if comp_type is not None:
        entry["compensation_type"] = comp_type
    return entry


def aggregate_salary_insights(jobs: Iterable[JobPosting]) -> dict[str, Any]:
    """Aggregate disclosed salaries per (currency, period) bucket with low-n guards."""
    buckets: dict[tuple[str, str], list[float]] = defaultdict(list)
    typed_buckets: dict[tuple[str, str, str], list[float]] = defaultdict(list)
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
        comp_type = classify_compensation_type(job, sig)
        typed_buckets[(comp_type, sig.currency, sig.period)].append(midpoint)

    by_bucket = [
        _summarize_bucket(vals, currency=currency, period=period)
        for (currency, period), vals in sorted(buckets.items())
    ]
    by_typed = [
        _summarize_bucket(vals, currency=currency, period=period, comp_type=comp_type)
        for (comp_type, currency, period), vals in sorted(typed_buckets.items())
    ]
    disclosure_rate = round((disclosed / total) * 100.0, 2) if total > 0 else 0.0

    return {
        "jobs_analyzed": total,
        "disclosed_count": disclosed,
        "undisclosed_count": total - disclosed,
        "disclosure_rate_pct": disclosure_rate,
        "buckets": by_bucket,
        "buckets_by_compensation_type": by_typed,
        "methodology": {
            "midpoint_formula": "(min_amount + max_amount) / 2",
            "incomplete_range": "single_endpoint_treated_as_point_estimate",
            "annualization_assumptions": {"annual": 1, "monthly": 12, "hourly": 2080},
            "low_sample_threshold": 3,
            "quartile_threshold": 4,
            "currency_mixing": "forbidden_unless_explicit_rates",
        },
    }
