"""Application intelligence: traceable candidate evidence, matching and preparation.

The package is deliberately free of network access and external LLM calls. Every
statement it produces cites an evidence record, and uncertain information is
reported as uncertain rather than filled in.
"""

from __future__ import annotations

from career_scout.appintel.models import (
    EmploymentPeriod,
    Evidence,
    ExtractedResume,
    PartialDate,
    SourceRef,
    merge_employment_periods,
)

__all__ = [
    "EmploymentPeriod",
    "Evidence",
    "ExtractedResume",
    "PartialDate",
    "SourceRef",
    "merge_employment_periods",
]
