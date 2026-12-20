"""Application outcome intelligence over existing tracked applications.

Every rate names its numerator and denominator. Pending applications are never
treated as rejections, small samples are flagged, and observational differences
are reported without causal claims.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from statistics import median
from typing import Any

_RESPONSE_STATUSES = frozenset(
    {"acknowledged", "assessment", "interview", "offer", "rejected"}
)
_INTERVIEW_STATUSES = frozenset({"interview", "offer"})
_OFFER_STATUSES = frozenset({"offer"})
_FINAL_STATUSES = frozenset({"offer", "rejected", "ghosted", "dismissed"})
_APPLIED_STATUSES = frozenset(
    {
        "applied",
        "acknowledged",
        "assessment",
        "interview",
        "offer",
        "rejected",
        "ghosted",
    }
)


@dataclass
class Metric:
    label: str
    numerator: int
    denominator: int
    note: str = ""
    small_sample: bool = False

    @property
    def value(self) -> float | None:
        return round(self.numerator / self.denominator, 3) if self.denominator else None

    def to_dict(self) -> dict[str, object]:
        return {
            "label": self.label,
            "numerator": self.numerator,
            "denominator": self.denominator,
            "value": self.value,
            "note": self.note,
            "small_sample": self.small_sample,
        }


@dataclass
class Distribution:
    label: str
    values: list[float]

    def to_dict(self) -> dict[str, object]:
        if not self.values:
            return {
                "label": self.label,
                "n": 0,
                "median": None,
                "min": None,
                "max": None,
            }
        return {
            "label": self.label,
            "n": len(self.values),
            "median": round(median(self.values), 2),
            "min": round(min(self.values), 2),
            "max": round(max(self.values), 2),
        }


@dataclass
class AppRecord:
    url: str
    title: str = ""
    company: str = ""
    source: str = ""
    profile_name: str = ""
    status: str = ""
    applied_at: datetime | None = None
    responded_at: datetime | None = None
    interviewed: bool = False
    offered: bool = False
    rejected: bool = False
    pending: bool = True
    events: list[tuple[str, datetime]] = field(default_factory=list)


@dataclass
class OutcomeAnalytics:
    generated_at: str
    window_days: int | None
    totals: dict[str, int]
    denominators: dict[str, str]
    response_rate: Metric
    interview_conversion: Metric
    offer_conversion_from_interviews: Metric
    offer_conversion_from_applications: Metric
    time_to_first_response: Distribution
    stage_durations: dict[str, Distribution]
    follow_up: dict[str, object]
    resume_versions: list[dict[str, object]]
    groups: dict[str, list[dict[str, object]]]
    prioritisation: list[dict[str, object]]
    sample_warnings: list[str]
    limitations: list[str]

    def to_dict(self) -> dict[str, object]:
        return {
            "generated_at": self.generated_at,
            "window_days": self.window_days,
            "totals": dict(self.totals),
            "denominators": dict(self.denominators),
            "response_rate": self.response_rate.to_dict(),
            "interview_conversion": self.interview_conversion.to_dict(),
            "offer_conversion_from_interviews": (
                self.offer_conversion_from_interviews.to_dict()
            ),
            "offer_conversion_from_applications": (
                self.offer_conversion_from_applications.to_dict()
            ),
            "time_to_first_response_days": self.time_to_first_response.to_dict(),
            "stage_durations_days": {
                key: value.to_dict() for key, value in self.stage_durations.items()
            },
            "follow_up": dict(self.follow_up),
            "resume_versions": list(self.resume_versions),
            "groups": dict(self.groups),
            "prioritisation": list(self.prioritisation),
            "sample_warnings": list(self.sample_warnings),
            "limitations": list(self.limitations),
        }


def _parse_ts(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _status(value: Any) -> str:
    return str(value or "").strip().lower()


def _records(
    applications: list[Any], events: list[dict[str, Any]], *, cutoff: datetime | None
) -> list[AppRecord]:
    events_by_url: dict[str, list[tuple[str, datetime]]] = defaultdict(list)
    for event in events:
        url = str(event.get("canonical_url") or "")
        ts = _parse_ts(event.get("created_at"))
        if url and ts is not None:
            events_by_url[url].append((_status(event.get("status")), ts))
    records: list[AppRecord] = []
    for entry in applications:
        url = str(getattr(entry, "canonical_url", "") or "")
        if not url:
            continue
        entry_events = sorted(events_by_url.get(url, []), key=lambda pair: pair[1])
        status = _status(getattr(entry, "status", ""))
        if hasattr(getattr(entry, "status", None), "value"):
            status = _status(entry.status.value)
        applied_at = _parse_ts(getattr(entry, "applied_at", None))
        if applied_at is None:
            applied_at = next(
                (ts for st, ts in entry_events if st in _APPLIED_STATUSES), None
            )
        if cutoff is not None and applied_at is not None and applied_at < cutoff:
            continue
        record = AppRecord(
            url=url,
            title=str(getattr(entry, "title", "") or ""),
            company=str(getattr(entry, "company", "") or ""),
            source=str(getattr(entry, "source", "") or ""),
            profile_name=str(getattr(entry, "profile_name", "") or ""),
            status=status,
            applied_at=applied_at,
            events=entry_events,
        )
        statuses = [st for st, _ts in entry_events]
        if status and (not statuses or statuses[-1] != status):
            statuses.append(status)
        response = next(
            (ts for st, ts in entry_events if st in _RESPONSE_STATUSES), None
        )
        record.responded_at = response
        record.interviewed = any(st in _INTERVIEW_STATUSES for st in statuses)
        record.offered = any(st in _OFFER_STATUSES for st in statuses)
        record.rejected = any(st in {"rejected"} for st in statuses)
        record.pending = not (record.offered or record.rejected or status == "ghosted")
        records.append(record)
    return records


def _group(records: list[AppRecord], key: str) -> list[dict[str, object]]:
    buckets: dict[str, list[AppRecord]] = defaultdict(list)
    for record in records:
        if key == "period":
            label = (
                record.applied_at.strftime("%Y-%m") if record.applied_at else "undated"
            )
        else:
            label = getattr(record, key) or "unknown"
        buckets[label].append(record)
    out: list[dict[str, object]] = []
    for label, items in sorted(buckets.items()):
        applied = [
            r
            for r in items
            if r.applied_at is not None or r.status in _APPLIED_STATUSES
        ]
        responded = [r for r in applied if r.responded_at is not None]
        interviewed = [r for r in applied if r.interviewed]
        out.append(
            {
                "group": label,
                "tracked": len(items),
                "applied": len(applied),
                "responded": len(responded),
                "interviewed": len(interviewed),
                "response_rate": (
                    round(len(responded) / len(applied), 3) if applied else None
                ),
                "interview_rate": (
                    round(len(interviewed) / len(applied), 3) if applied else None
                ),
                "small_sample": len(applied) < 5,
            }
        )
    return out


def analyze_outcomes(
    applications: list[Any],
    events: list[dict[str, Any]],
    *,
    now: datetime | None = None,
    period_days: int | None = None,
    small_sample: int = 5,
) -> OutcomeAnalytics:
    """Compute explicit, denominator-aware application analytics."""
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(days=period_days) if period_days else None
    records = _records(applications, events, cutoff=cutoff)

    applied = [
        r for r in records if r.applied_at is not None or r.status in _APPLIED_STATUSES
    ]
    responded = [r for r in applied if r.responded_at is not None]
    interviewed = [r for r in applied if r.interviewed]
    offered = [r for r in applied if r.offered]
    rejected = [r for r in applied if r.rejected]
    pending = [r for r in applied if r.pending]
    undated = [r for r in records if r.applied_at is None]

    response_rate = Metric(
        "Response rate (any response / applied)",
        len(responded),
        len(applied),
        "A rejection counts as a response; silence does not.",
        small_sample=len(applied) < small_sample,
    )
    interview_conversion = Metric(
        "Interview conversion (interviewed / applied)",
        len(interviewed),
        len(applied),
        "Counts an application once even with several interview events.",
        small_sample=len(applied) < small_sample,
    )
    offer_from_interviews = Metric(
        "Offer conversion (offers / interviewed)",
        len(offered),
        len(interviewed),
        "Conditional on reaching at least one interview.",
        small_sample=len(interviewed) < small_sample,
    )
    offer_from_applied = Metric(
        "Offer conversion (offers / applied)",
        len(offered),
        len(applied),
        "Unconditional, so it is always lower than the conditional rate.",
        small_sample=len(applied) < small_sample,
    )

    first_response = Distribution(
        "Days from application to first response",
        [
            (r.responded_at - r.applied_at).total_seconds() / 86400
            for r in responded
            if r.applied_at is not None
            and r.responded_at is not None
            and r.responded_at >= r.applied_at
        ],
    )

    transitions: dict[str, list[float]] = defaultdict(list)
    for record in records:
        ordered = sorted(record.events, key=lambda pair: pair[1])
        for (from_status, from_ts), (to_status, to_ts) in pairwise(ordered):
            if to_ts >= from_ts:
                transitions[f"{from_status} -> {to_status}"].append(
                    (to_ts - from_ts).total_seconds() / 86400
                )
    stage_durations = {
        key: Distribution(key, values) for key, values in sorted(transitions.items())
    }

    with_follow_up = [r for r in applied if any("follow" in st for st, _ in r.events)]
    follow_ids = {id(r) for r in with_follow_up}
    without_follow_up = [r for r in applied if id(r) not in follow_ids]
    if len(with_follow_up) >= small_sample and len(without_follow_up) >= small_sample:
        follow_up: dict[str, object] = {
            "status": "observational",
            "with_follow_up": {
                "n": len(with_follow_up),
                "response_rate": round(
                    sum(1 for r in with_follow_up if r.responded_at)
                    / len(with_follow_up),
                    3,
                ),
            },
            "without_follow_up": {
                "n": len(without_follow_up),
                "response_rate": round(
                    sum(1 for r in without_follow_up if r.responded_at)
                    / len(without_follow_up),
                    3,
                ),
            },
            "note": (
                "Groups are self-selected; this difference is not causal evidence "
                "that following up changes outcomes."
            ),
        }
    else:
        follow_up = {
            "status": "insufficient_data",
            "note": (
                "Fewer than five applications in one group; no follow-up comparison "
                "is reported."
            ),
        }

    version_groups: dict[str, list[AppRecord]] = defaultdict(list)
    for record in applied:
        version_groups[record.profile_name or "unassigned"].append(record)
    resume_versions: list[dict[str, object]] = []
    for version, items in sorted(version_groups.items()):
        version_applied = len(items)
        version_responded = sum(1 for r in items if r.responded_at)
        version_interviewed = sum(1 for r in items if r.interviewed)
        resume_versions.append(
            {
                "resume_version": version,
                "applied": version_applied,
                "responded": version_responded,
                "interviewed": version_interviewed,
                "response_rate": (
                    round(version_responded / version_applied, 3)
                    if version_applied
                    else None
                ),
                "comparison_allowed": version_applied >= small_sample,
                "note": (
                    "Descriptive only. Versions are not randomly assigned and no "
                    "version guarantees a better hiring outcome."
                    if version_applied >= small_sample
                    else "Insufficient sample for comparison."
                ),
            }
        )

    source_groups = _group(applied, "source")
    prioritisation = [
        {
            "source": row["group"],
            "observed_interview_rate": row["interview_rate"],
            "n": row["applied"],
            "descriptive_only": True,
        }
        for row in source_groups
        if not row["small_sample"] and row["interview_rate"] is not None
    ]
    prioritisation.sort(key=lambda row: -(row["observed_interview_rate"] or 0.0))

    warnings: list[str] = []
    for metric in (
        response_rate,
        interview_conversion,
        offer_from_interviews,
        offer_from_applied,
    ):
        if metric.small_sample:
            warnings.append(
                f"Small sample for {metric.label!r} (n={metric.denominator})."
            )
    if undated:
        warnings.append(
            f"{len(undated)} tracked application(s) have no application date and are "
            "excluded from time-based rates."
        )
    if pending:
        warnings.append(
            f"{len(pending)} application(s) are still pending; they are not rejections."
        )

    totals = {
        "tracked": len(records),
        "applied": len(applied),
        "responded": len(responded),
        "interviewed": len(interviewed),
        "offered": len(offered),
        "rejected": len(rejected),
        "pending": len(pending),
        "undated": len(undated),
    }
    denominators = {
        "response_rate": "applications with an application date or applied-or-later status",
        "interview_conversion": "same applied denominator",
        "offer_conversion_from_interviews": "applications that reached an interview",
        "offer_conversion_from_applications": "all applied applications",
        "time_to_first_response": "responded applications with a known application date",
        "stage_durations": "consecutive events within one application",
    }
    return OutcomeAnalytics(
        generated_at=now.isoformat(),
        window_days=period_days,
        totals=totals,
        denominators=denominators,
        response_rate=response_rate,
        interview_conversion=interview_conversion,
        offer_conversion_from_interviews=offer_from_interviews,
        offer_conversion_from_applications=offer_from_applied,
        time_to_first_response=first_response,
        stage_durations=stage_durations,
        follow_up=follow_up,
        resume_versions=resume_versions,
        groups={
            "by_source": source_groups,
            "by_company": _group(applied, "company"),
            "by_role": _group(applied, "title"),
            "by_period": _group(applied, "period"),
            "by_resume_version": _group(applied, "profile_name"),
        },
        prioritisation=prioritisation[:10],
        sample_warnings=warnings,
        limitations=[
            "Statuses are self-reported and may be incomplete.",
            "Pending applications are censored, not failed.",
            "Observational differences do not establish causation.",
            "Resume versions and sources are not randomly assigned.",
            "No result here predicts hiring outcomes.",
        ],
    )


def status_histogram(records: list[AppRecord]) -> dict[str, int]:
    return dict(Counter(record.status or "unknown" for record in records))
