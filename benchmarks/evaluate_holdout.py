"""Evaluate a held-out synthetic relevance set. Run with the package installed."""

import json
from datetime import UTC, datetime
from pathlib import Path

from career_scout.models import JobPosting, ResumeProfile
from career_scout.rank import score_job
from career_scout.skills import match_query_to_job, parse_query_intent

data = json.loads(Path(__file__).with_name("release-v030-holdout.json").read_text())
intent = parse_query_intent(data["query"])
profile = ResumeProfile(
    titles=[data["query"]],
    seniority_band="intern",
    years_experience=0,
    locations=["India"],
    skills=["Python", "Go", "C", "Git"],
)
rows = []
for posting in data["postings"]:
    job = JobPosting.model_validate(
        {
            **{
                k: v
                for k, v in posting.items()
                if k not in ("id", "query_label", "eligibility_label")
            },
            "url": f"https://example.org/jobs/{posting['id']}",
            "source": "holdout",
        }
    )
    matched = match_query_to_job(intent, job)
    eligibility = score_job(
        profile, job, now=datetime(2026, 12, 20, tzinfo=UTC)
    ).eligibility
    rows.append(
        {
            "id": posting["id"],
            "title": job.title,
            "query_label": posting["query_label"],
            "matched": matched,
            "eligibility_label": posting["eligibility_label"],
            "eligibility": eligibility,
        }
    )
print(json.dumps(rows, indent=2))
