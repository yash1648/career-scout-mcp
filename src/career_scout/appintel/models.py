"""Shared candidate evidence model.

Every extracted claim keeps a source reference, a confidence status and a stable
identifier. Nothing in this module invents a fact: values are copied from the
document, and derived values (durations, totals) are marked ``inferred``.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import date

# Evidence provenance classes. The order is meaningful: a later class is weaker.
EVIDENCE_STATUSES = (
    "explicit",
    "user_confirmed",
    "inferred",
    "ambiguous",
    "unknown",
)
_STRONG_STATUSES = frozenset({"explicit", "user_confirmed"})

EVIDENCE_KINDS = (
    "skill",
    "experience",
    "education",
    "certification",
    "project",
    "achievement",
    "metric",
    "contact",
    "summary",
    "unknown",
)

MONTHS_PER_YEAR = 12


@dataclass(frozen=True)
class SourceRef:
    """Where a claim came from: a named section and a 1-based line range."""

    section: str
    line_start: int
    line_end: int

    def label(self) -> str:
        if self.line_start <= 0:
            return self.section
        if self.line_end > self.line_start:
            return f"{self.section} lines {self.line_start}-{self.line_end}"
        return f"{self.section} line {self.line_start}"

    def to_dict(self) -> dict[str, object]:
        return {
            "section": self.section,
            "line_start": self.line_start,
            "line_end": self.line_end,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, object]) -> SourceRef:
        return cls(
            section=str(raw.get("section", "")),
            line_start=int(raw.get("line_start", 0) or 0),
            line_end=int(raw.get("line_end", 0) or 0),
        )


def make_evidence_id(kind: str, value: str, source: SourceRef) -> str:
    """Stable identity for an evidence record.

    Deterministic so that a generated statement can cite the same ID across
    runs, exports and resume versions.
    """
    raw = "|".join(
        (
            kind.lower(),
            " ".join(value.lower().split()),
            source.section.lower(),
            str(source.line_start),
        )
    )
    return "ev-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


@dataclass
class Evidence:
    """One traceable claim extracted from a candidate document or confirmed by the user."""

    evidence_id: str
    kind: str
    value: str
    status: str
    source: SourceRef
    excerpt: str = ""
    metadata: dict[str, object] = field(default_factory=dict)

    @property
    def is_strong(self) -> bool:
        return self.status in _STRONG_STATUSES

    def to_dict(self) -> dict[str, object]:
        return {
            "evidence_id": self.evidence_id,
            "kind": self.kind,
            "value": self.value,
            "status": self.status,
            "source": self.source.to_dict(),
            "source_label": self.source.label(),
            "excerpt": self.excerpt,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, object]) -> Evidence:
        return cls(
            evidence_id=str(raw.get("evidence_id", "")),
            kind=str(raw.get("kind", "unknown")),
            value=str(raw.get("value", "")),
            status=str(raw.get("status", "unknown")),
            source=SourceRef.from_dict(dict(raw.get("source") or {})),
            excerpt=str(raw.get("excerpt", "")),
            metadata=dict(raw.get("metadata") or {}),
        )


@dataclass(frozen=True)
class PartialDate:
    """A date with explicit precision; missing components stay missing."""

    year: int
    month: int | None = None
    day: int | None = None
    raw: str = ""

    @property
    def precision(self) -> str:
        if self.day is not None:
            return "day"
        if self.month is not None:
            return "month"
        return "year"

    @property
    def is_complete(self) -> bool:
        return self.month is not None

    def month_index(self) -> int:
        """Absolute month index; a missing month is anchored to January.

        Callers that need a range use :meth:`month_bounds` instead of trusting
        this anchor.
        """
        return self.year * MONTHS_PER_YEAR + ((self.month or 1) - 1)

    def month_bounds(self) -> tuple[int, int]:
        """Earliest and latest month index this date could mean."""
        if self.month is not None:
            idx = self.year * MONTHS_PER_YEAR + (self.month - 1)
            return idx, idx
        return self.year * MONTHS_PER_YEAR, self.year * MONTHS_PER_YEAR + 11

    def label(self) -> str:
        if self.month is not None and self.day is not None:
            return f"{self.year:04d}-{self.month:02d}-{self.day:02d}"
        if self.month is not None:
            return f"{self.year:04d}-{self.month:02d}"
        return f"{self.year:04d}"

    def to_dict(self) -> dict[str, object]:
        return {
            "year": self.year,
            "month": self.month,
            "day": self.day,
            "raw": self.raw,
            "precision": self.precision,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, object]) -> PartialDate | None:
        year = raw.get("year")
        if year is None:
            return None
        month = raw.get("month")
        day = raw.get("day")
        return cls(
            year=int(year),
            month=int(month) if month is not None else None,
            day=int(day) if day is not None else None,
            raw=str(raw.get("raw", "")),
        )


@dataclass
class EmploymentPeriod:
    """One employment entry with explicit date precision and derived durations."""

    title: str
    employer: str
    start: PartialDate | None
    end: PartialDate | None
    is_current: bool = False
    evidence_ids: list[str] = field(default_factory=list)
    source: SourceRef | None = None
    raw: str = ""

    def _end_bounds(self, today: date) -> tuple[int, int] | None:
        if self.is_current or self.end is None:
            if self.is_current:
                idx = today.year * MONTHS_PER_YEAR + (today.month - 1)
                return idx, idx
            return None
        return self.end.month_bounds()

    def month_range(self, today: date) -> tuple[int, int, int] | None:
        """Return ``(min_months, estimate_months, max_months)`` or ``None``.

        ``min_months`` is the shortest plausible duration, ``max_months`` the
        longest. A caller deciding a hard experience cutoff must use the
        maximum: uncertainty may never create an incompatibility.
        """
        if self.start is None:
            return None
        end_bounds = self._end_bounds(today)
        if end_bounds is None:
            return None
        s_lo, s_hi = self.start.month_bounds()
        e_lo, e_hi = end_bounds
        min_months = max(0, (e_lo - s_hi) + 1)
        max_months = max(0, (e_hi - s_lo) + 1)
        s_mid = (s_lo + s_hi) / 2
        e_mid = (e_lo + e_hi) / 2
        estimate = max(0, round(e_mid - s_mid + 1))
        return min_months, estimate, max_months

    def to_dict(self, today: date | None = None) -> dict[str, object]:
        out: dict[str, object] = {
            "title": self.title,
            "employer": self.employer,
            "start": self.start.to_dict() if self.start else None,
            "end": self.end.to_dict() if self.end else None,
            "is_current": self.is_current,
            "evidence_ids": list(self.evidence_ids),
            "source": self.source.to_dict() if self.source else None,
            "raw": self.raw,
        }
        if today is not None:
            rng = self.month_range(today)
            if rng:
                out["duration_months"] = {
                    "min": rng[0],
                    "estimate": rng[1],
                    "max": rng[2],
                    "precision": (
                        "exact"
                        if self.start
                        and self.start.is_complete
                        and (
                            self.end is None or self.is_current or self.end.is_complete
                        )
                        else "approximate"
                    ),
                }
        return out

    @classmethod
    def from_dict(cls, raw: dict[str, object]) -> EmploymentPeriod:
        start = raw.get("start")
        end = raw.get("end")
        source = raw.get("source")
        return cls(
            title=str(raw.get("title", "")),
            employer=str(raw.get("employer", "")),
            start=PartialDate.from_dict(dict(start)) if start else None,
            end=PartialDate.from_dict(dict(end)) if end else None,
            is_current=bool(raw.get("is_current", False)),
            evidence_ids=[str(x) for x in raw.get("evidence_ids") or []],
            source=SourceRef.from_dict(dict(source)) if source else None,
            raw=str(raw.get("raw", "")),
        )


@dataclass
class EmploymentTotals:
    """Union of employment intervals so overlapping roles are counted once."""

    min_months: int
    estimate_months: int
    max_months: int
    counted_periods: int
    skipped_periods: int
    overlaps_merged: int

    @property
    def estimate_years(self) -> float:
        return round(self.estimate_months / MONTHS_PER_YEAR, 2)

    @property
    def min_years(self) -> float:
        return round(self.min_months / MONTHS_PER_YEAR, 2)

    @property
    def max_years(self) -> float:
        return round(self.max_months / MONTHS_PER_YEAR, 2)

    def to_dict(self) -> dict[str, object]:
        return {
            "min_months": self.min_months,
            "estimate_months": self.estimate_months,
            "max_months": self.max_months,
            "min_years": self.min_years,
            "estimate_years": self.estimate_years,
            "max_years": self.max_years,
            "counted_periods": self.counted_periods,
            "skipped_periods": self.skipped_periods,
            "overlaps_merged": self.overlaps_merged,
        }


def _merge_intervals(
    intervals: list[tuple[int, int]],
) -> tuple[list[tuple[int, int]], int]:
    if not intervals:
        return [], 0
    ordered = sorted(intervals)
    merged = [ordered[0]]
    overlaps = 0
    for lo, hi in ordered[1:]:
        last_lo, last_hi = merged[-1]
        if lo <= last_hi + 1:
            if lo <= last_hi:
                overlaps += 1
            merged[-1] = (last_lo, max(last_hi, hi))
        else:
            merged.append((lo, hi))
    return merged, overlaps


def merge_employment_periods(
    periods: list[EmploymentPeriod], *, today: date
) -> EmploymentTotals:
    """Union employment months; overlapping roles are never double-counted."""
    mins: list[tuple[int, int]] = []
    estimates: list[tuple[int, int]] = []
    maxes: list[tuple[int, int]] = []
    skipped = 0
    for period in periods:
        rng = period.month_range(today)
        if rng is None:
            skipped += 1
            continue
        min_m, est_m, max_m = rng
        start = period.start.month_bounds()[0] if period.start else 0
        # Interval shapes are anchored on the plausible start/end bounds.
        s_lo, s_hi = period.start.month_bounds() if period.start else (start, start)
        mins.append((s_hi, s_hi + max(min_m - 1, 0)))
        estimates.append(((s_lo + s_hi) // 2, (s_lo + s_hi) // 2 + max(est_m - 1, 0)))
        maxes.append((s_lo, s_lo + max(max_m - 1, 0)))
    merged_min, overlaps_min = _merge_intervals(mins)
    merged_est, _ = _merge_intervals(estimates)
    merged_max, _ = _merge_intervals(maxes)
    return EmploymentTotals(
        min_months=sum(hi - lo + 1 for lo, hi in merged_min),
        estimate_months=sum(hi - lo + 1 for lo, hi in merged_est),
        max_months=sum(hi - lo + 1 for lo, hi in merged_max),
        counted_periods=len(periods) - skipped,
        skipped_periods=skipped,
        overlaps_merged=overlaps_min,
    )


@dataclass
class ExtractedResume:
    """Structured evidence extracted from one bounded document."""

    format: str
    text_sha256: str
    text_chars: int
    evidence: list[Evidence] = field(default_factory=list)
    employments: list[EmploymentPeriod] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    contact_flags: dict[str, bool] = field(default_factory=dict)
    truncated: bool = False
    text: str = ""
    sections: list[str] = field(default_factory=list)
    source_sha256: str = ""

    def by_kind(self, kind: str) -> list[Evidence]:
        return [e for e in self.evidence if e.kind == kind]

    def skills(self) -> list[str]:
        out: list[str] = []
        for ev in self.evidence:
            if ev.kind == "skill" and ev.value not in out:
                out.append(ev.value)
        return out

    def to_dict(self, *, today: date | None = None) -> dict[str, object]:
        out: dict[str, object] = {
            "format": self.format,
            "text_sha256": self.text_sha256,
            "text_chars": self.text_chars,
            "truncated": self.truncated,
            "warnings": list(self.warnings),
            "contact_flags": dict(self.contact_flags),
            "sections": list(self.sections),
            "evidence": [e.to_dict() for e in self.evidence],
            "employments": [p.to_dict(today) for p in self.employments],
        }
        if today is not None:
            out["employment_totals"] = merge_employment_periods(
                self.employments, today=today
            ).to_dict()
        return out
