"""Resumable, rate-limited ATS company registry validator.

Validates official company career pages via ``discover_ats_boards`` (respecting
robots.txt and SSRF protections) and verifies each discovered ATS board endpoint
returns HTTP 200 with valid structured postings. Never guesses or fabricates tokens.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
from pathlib import Path
from typing import Any

import httpx

from career_scout.adapters.ats_boards import (
    ATSBoardConfig,
    ATSBoardsAdapter,
    build_board_url,
)
from career_scout.adapters.base import (
    ClientConfig,
    PortalFetchError,
    RetryPolicy,
    create_http_client,
)
from career_scout.ats_discovery import discover_ats_boards
from career_scout.models import now_utc

CANDIDATE_COMPANIES: list[dict[str, Any]] = [
    # Indian Product & Startups
    {
        "company_name": "Razorpay",
        "company_website": "https://razorpay.com/jobs/",
        "categories": ["india_product", "india_startup"],
    },
    {
        "company_name": "Groww",
        "company_website": "https://groww.in/careers",
        "categories": ["india_product", "india_startup"],
    },
    {
        "company_name": "CRED",
        "company_website": "https://careers.cred.club/",
        "categories": ["india_product", "india_startup"],
    },
    {
        "company_name": "Postman",
        "company_website": "https://www.postman.com/company/careers/",
        "categories": ["india_product", "remote_india"],
    },
    {
        "company_name": "BrowserStack",
        "company_website": "https://www.browserstack.com/careers",
        "categories": ["india_product"],
    },
    {
        "company_name": "Zerodha",
        "company_website": "https://zerodha.com/careers/",
        "categories": ["india_product"],
    },
    {
        "company_name": "PhonePe",
        "company_website": "https://www.phonepe.com/careers/",
        "categories": ["india_product"],
    },
    {
        "company_name": "Meesho",
        "company_website": "https://www.meesho.io/jobs",
        "categories": ["india_product", "india_startup"],
    },
    {
        "company_name": "Freshworks",
        "company_website": "https://www.freshworks.com/company/careers/",
        "categories": ["india_product"],
    },
    {
        "company_name": "Chargebee",
        "company_website": "https://www.chargebee.com/company/careers/",
        "categories": ["india_product", "remote_india"],
    },
    {
        "company_name": "Druva",
        "company_website": "https://www.druva.com/about/careers",
        "categories": ["india_product"],
    },
    {
        "company_name": "Hasura",
        "company_website": "https://hasura.io/careers/",
        "categories": ["india_startup", "remote_india"],
    },
    {
        "company_name": "Appsmith",
        "company_website": "https://www.appsmith.com/careers",
        "categories": ["india_startup", "remote_india"],
    },
    {
        "company_name": "Sprinto",
        "company_website": "https://sprinto.com/careers/",
        "categories": ["india_startup"],
    },
    {
        "company_name": "Zepto",
        "company_website": "https://www.zeptonow.com/careers",
        "categories": ["india_startup"],
    },
    {
        "company_name": "Khatabook",
        "company_website": "https://khatabook.com/careers",
        "categories": ["india_startup"],
    },
    {
        "company_name": "Unacademy",
        "company_website": "https://unacademy.com/careers",
        "categories": ["india_startup"],
    },
    {
        "company_name": "Smallcase",
        "company_website": "https://www.smallcase.com/careers/",
        "categories": ["india_startup"],
    },
    {
        "company_name": "Jupiter",
        "company_website": "https://jupiter.money/careers/",
        "categories": ["india_startup"],
    },
    {
        "company_name": "Slice",
        "company_website": "https://www.sliceit.com/careers",
        "categories": ["india_startup"],
    },
    {
        "company_name": "Acko",
        "company_website": "https://www.acko.com/careers/",
        "categories": ["india_startup"],
    },
    {
        "company_name": "Dream11",
        "company_website": "https://www.dreamsports.group/careers/",
        "categories": ["india_product"],
    },
    {
        "company_name": "MoEngage",
        "company_website": "https://www.moengage.com/careers/",
        "categories": ["india_product"],
    },
    {
        "company_name": "CleverTap",
        "company_website": "https://clevertap.com/careers/",
        "categories": ["india_product"],
    },
    {
        "company_name": "Icertis",
        "company_website": "https://www.icertis.com/careers/",
        "categories": ["india_product"],
    },
    {
        "company_name": "Gupshup",
        "company_website": "https://www.gupshup.io/careers",
        "categories": ["india_product"],
    },
    {
        "company_name": "LambdaTest",
        "company_website": "https://www.lambdatest.com/career",
        "categories": ["india_product", "remote_india"],
    },
    {
        "company_name": "Observe.AI",
        "company_website": "https://www.observe.ai/careers",
        "categories": ["india_startup"],
    },
    {
        "company_name": "Innovaccer",
        "company_website": "https://innovaccer.com/careers/",
        "categories": ["india_product"],
    },
    {
        "company_name": "Zetwerk",
        "company_website": "https://www.zetwerk.com/careers/",
        "categories": ["india_startup"],
    },
    # MNCs Hiring in India & Remote-from-India
    {
        "company_name": "Stripe",
        "company_website": "https://stripe.com/jobs",
        "categories": ["mnc_india", "internship_friendly"],
    },
    {
        "company_name": "Rippling",
        "company_website": "https://www.rippling.com/careers",
        "categories": ["mnc_india", "internship_friendly"],
    },
    {
        "company_name": "Atlassian",
        "company_website": "https://www.atlassian.com/company/careers",
        "categories": ["mnc_india", "remote_india", "internship_friendly"],
    },
    {
        "company_name": "Databricks",
        "company_website": "https://www.databricks.com/company/careers",
        "categories": ["mnc_india", "internship_friendly"],
    },
    {
        "company_name": "Cloudflare",
        "company_website": "https://www.cloudflare.com/careers/",
        "categories": ["mnc_india", "internship_friendly"],
    },
    {
        "company_name": "GitLab",
        "company_website": "https://about.gitlab.com/jobs/",
        "categories": ["remote_india", "mnc_india"],
    },
    {
        "company_name": "Grafana Labs",
        "company_website": "https://grafana.com/about/careers/",
        "categories": ["remote_india"],
    },
    {
        "company_name": "Supabase",
        "company_website": "https://supabase.com/careers",
        "categories": ["remote_india"],
    },
    {
        "company_name": "PostHog",
        "company_website": "https://posthog.com/careers",
        "categories": ["remote_india"],
    },
    {
        "company_name": "Linear",
        "company_website": "https://linear.app/careers",
        "categories": ["global_remote"],
    },
    {
        "company_name": "Notion",
        "company_website": "https://www.notion.so/careers",
        "categories": ["mnc_india", "internship_friendly"],
    },
    {
        "company_name": "Figma",
        "company_website": "https://www.figma.com/careers/",
        "categories": ["global_remote", "internship_friendly"],
    },
    {
        "company_name": "Coinbase",
        "company_website": "https://www.coinbase.com/careers",
        "categories": ["mnc_india", "remote_india"],
    },
    {
        "company_name": "Twilio",
        "company_website": "https://www.twilio.com/en-us/company/jobs",
        "categories": ["mnc_india"],
    },
    {
        "company_name": "Elastic",
        "company_website": "https://www.elastic.co/about/careers",
        "categories": ["remote_india", "mnc_india"],
    },
    {
        "company_name": "MongoDB",
        "company_website": "https://www.mongodb.com/careers",
        "categories": ["mnc_india", "internship_friendly"],
    },
    {
        "company_name": "Confluent",
        "company_website": "https://www.confluent.io/careers/",
        "categories": ["mnc_india"],
    },
    {
        "company_name": "Cockroach Labs",
        "company_website": "https://www.cockroachlabs.com/careers/",
        "categories": ["remote_india"],
    },
    {
        "company_name": "Sourcegraph",
        "company_website": "https://sourcegraph.com/jobs",
        "categories": ["remote_india"],
    },
    {
        "company_name": "Canonical",
        "company_website": "https://canonical.com/careers",
        "categories": ["remote_india", "mnc_india"],
    },
    {
        "company_name": "Automattic",
        "company_website": "https://automattic.com/work-with-us/",
        "categories": ["remote_india"],
    },
    {
        "company_name": "Doist",
        "company_website": "https://doist.com/careers",
        "categories": ["remote_india"],
    },
    {
        "company_name": "Zapier",
        "company_website": "https://zapier.com/jobs",
        "categories": ["remote_india"],
    },
    {
        "company_name": "Airbnb",
        "company_website": "https://careers.airbnb.com/",
        "categories": ["mnc_india", "internship_friendly"],
    },
    {
        "company_name": "Pinterest",
        "company_website": "https://www.pinterestcareers.com/",
        "categories": ["mnc_india"],
    },
    {
        "company_name": "Reddit",
        "company_website": "https://www.redditinc.com/careers",
        "categories": ["mnc_india"],
    },
    {
        "company_name": "Discord",
        "company_website": "https://discord.com/careers",
        "categories": ["global_remote"],
    },
    {
        "company_name": "Vercel",
        "company_website": "https://vercel.com/careers",
        "categories": ["global_remote"],
    },
    {
        "company_name": "Scale AI",
        "company_website": "https://scale.com/careers",
        "categories": ["global_remote", "internship_friendly"],
    },
    {
        "company_name": "Anthropic",
        "company_website": "https://www.anthropic.com/careers",
        "categories": ["global_remote", "internship_friendly"],
    },
    {
        "company_name": "Deel",
        "company_website": "https://www.deel.com/careers/",
        "categories": ["remote_india"],
    },
    {
        "company_name": "Remote",
        "company_website": "https://remote.com/careers",
        "categories": ["remote_india"],
    },
    {
        "company_name": "Tailscale",
        "company_website": "https://tailscale.com/careers",
        "categories": ["remote_india"],
    },
    {
        "company_name": "Sentry",
        "company_website": "https://sentry.io/careers/",
        "categories": ["mnc_india", "internship_friendly"],
    },
    {
        "company_name": "Datadog",
        "company_website": "https://careers.datadoghq.com/",
        "categories": ["mnc_india", "internship_friendly"],
    },
    {
        "company_name": "Snyk",
        "company_website": "https://snyk.io/careers/",
        "categories": ["remote_india"],
    },
    {
        "company_name": "HashiCorp",
        "company_website": "https://www.hashicorp.com/careers",
        "categories": ["remote_india", "mnc_india"],
    },
    {
        "company_name": "CircleCI",
        "company_website": "https://circleci.com/careers/",
        "categories": ["remote_india"],
    },
    {
        "company_name": "ClickHouse",
        "company_website": "https://clickhouse.com/company/careers",
        "categories": ["remote_india"],
    },
    {
        "company_name": "dbt Labs",
        "company_website": "https://www.getdbt.com/about/careers",
        "categories": ["remote_india"],
    },
    {
        "company_name": "Airbyte",
        "company_website": "https://airbyte.com/careers",
        "categories": ["remote_india"],
    },
    {
        "company_name": "Fivetran",
        "company_website": "https://www.fivetran.com/careers",
        "categories": ["mnc_india", "internship_friendly"],
    },
    {
        "company_name": "Astronomer",
        "company_website": "https://www.astronomer.io/careers/",
        "categories": ["remote_india"],
    },
    {
        "company_name": "Temporal",
        "company_website": "https://temporal.io/careers",
        "categories": ["remote_india"],
    },
    {
        "company_name": "Kong",
        "company_website": "https://konghq.com/careers",
        "categories": ["remote_india", "mnc_india"],
    },
    {
        "company_name": "Neon",
        "company_website": "https://neon.tech/careers",
        "categories": ["remote_india"],
    },
    {
        "company_name": "Render",
        "company_website": "https://render.com/careers",
        "categories": ["remote_india"],
    },
    {
        "company_name": "Fly.io",
        "company_website": "https://fly.io/jobs/",
        "categories": ["remote_india"],
    },
    {
        "company_name": "Retool",
        "company_website": "https://retool.com/careers",
        "categories": ["global_remote", "internship_friendly"],
    },
    {
        "company_name": "Vanta",
        "company_website": "https://www.vanta.com/company/careers",
        "categories": ["global_remote"],
    },
    {
        "company_name": "Drata",
        "company_website": "https://drata.com/careers",
        "categories": ["global_remote"],
    },
    {
        "company_name": "1Password",
        "company_website": "https://1password.com/jobs/",
        "categories": ["remote_india"],
    },
    {
        "company_name": "Bitwarden",
        "company_website": "https://bitwarden.com/careers/",
        "categories": ["remote_india"],
    },
    {
        "company_name": "Hugging Face",
        "company_website": "https://huggingface.co/jobs",
        "categories": ["global_remote", "internship_friendly"],
    },
    {
        "company_name": "Weights & Biases",
        "company_website": "https://wandb.ai/careers",
        "categories": ["global_remote", "internship_friendly"],
    },
    {
        "company_name": "Cohere",
        "company_website": "https://cohere.com/careers",
        "categories": ["global_remote", "internship_friendly"],
    },
    {
        "company_name": "Mistral AI",
        "company_website": "https://mistral.ai/careers/",
        "categories": ["global_remote"],
    },
    {
        "company_name": "Dagster Labs",
        "company_website": "https://dagster.io/careers",
        "categories": ["remote_india"],
    },
    {
        "company_name": "PlanetScale",
        "company_website": "https://planetscale.com/careers",
        "categories": ["remote_india"],
    },
    {
        "company_name": "Clerk",
        "company_website": "https://clerk.com/careers",
        "categories": ["remote_india"],
    },
    {
        "company_name": "Resend",
        "company_website": "https://resend.com/careers",
        "categories": ["remote_india"],
    },
    {
        "company_name": "Cal.com",
        "company_website": "https://cal.com/jobs",
        "categories": ["remote_india"],
    },
    {
        "company_name": "ToolJet",
        "company_website": "https://www.tooljet.com/careers",
        "categories": ["india_startup", "remote_india"],
    },
    {
        "company_name": "ShareChat",
        "company_website": "https://sharechat.com/careers",
        "categories": ["india_startup"],
    },
    {
        "company_name": "InMobi",
        "company_website": "https://www.inmobi.com/company/careers/",
        "categories": ["india_product"],
    },
    {
        "company_name": "Cars24",
        "company_website": "https://www.cars24.com/careers/",
        "categories": ["india_startup"],
    },
    {
        "company_name": "Urban Company",
        "company_website": "https://www.urbancompany.com/careers",
        "categories": ["india_startup"],
    },
    {
        "company_name": "Delhivery",
        "company_website": "https://www.delhivery.com/careers/",
        "categories": ["india_product"],
    },
    {
        "company_name": "Nykaa",
        "company_website": "https://www.nykaa.com/careers",
        "categories": ["india_product"],
    },
    {
        "company_name": "Paytm",
        "company_website": "https://paytm.com/careers/",
        "categories": ["india_product"],
    },
    {
        "company_name": "Flipkart",
        "company_website": "https://www.flipkartcareers.com/",
        "categories": ["india_product", "internship_friendly"],
    },
    {
        "company_name": "Thoughtworks",
        "company_website": "https://www.thoughtworks.com/careers",
        "categories": ["mnc_india", "internship_friendly"],
    },
    {
        "company_name": "Wise",
        "company_website": "https://wise.jobs/",
        "categories": ["mnc_india", "internship_friendly"],
    },
    {
        "company_name": "Revolut",
        "company_website": "https://www.revolut.com/careers/",
        "categories": ["mnc_india", "remote_india"],
    },
    {
        "company_name": "Booking.com",
        "company_website": "https://jobs.booking.com/",
        "categories": ["mnc_india", "internship_friendly"],
    },
    {
        "company_name": "Agoda",
        "company_website": "https://careersatagoda.com/",
        "categories": ["mnc_india", "internship_friendly"],
    },
    {
        "company_name": "Spotify",
        "company_website": "https://www.lifeatspotify.com/jobs",
        "categories": ["mnc_india", "internship_friendly"],
    },
    {
        "company_name": "Shopify",
        "company_website": "https://www.shopify.com/careers",
        "categories": ["remote_india", "internship_friendly"],
    },
    {
        "company_name": "DigitalOcean",
        "company_website": "https://www.digitalocean.com/careers",
        "categories": ["mnc_india", "remote_india"],
    },
    {
        "company_name": "Fastly",
        "company_website": "https://www.fastly.com/about/careers",
        "categories": ["remote_india"],
    },
    {
        "company_name": "Neo4j",
        "company_website": "https://neo4j.com/jobs/",
        "categories": ["mnc_india", "remote_india"],
    },
    {
        "company_name": "Redis",
        "company_website": "https://redis.io/careers/",
        "categories": ["mnc_india", "remote_india"],
    },
    {
        "company_name": "Yugabyte",
        "company_website": "https://www.yugabyte.com/careers/",
        "categories": ["mnc_india", "remote_india"],
    },
    {
        "company_name": "Starburst",
        "company_website": "https://www.starburst.io/careers/",
        "categories": ["mnc_india", "remote_india"],
    },
    {
        "company_name": "LaunchDarkly",
        "company_website": "https://launchdarkly.com/careers/",
        "categories": ["global_remote"],
    },
    {
        "company_name": "Airtable",
        "company_website": "https://airtable.com/careers",
        "categories": ["global_remote", "internship_friendly"],
    },
    {
        "company_name": "Gusto",
        "company_website": "https://gusto.com/about/careers",
        "categories": ["global_remote", "internship_friendly"],
    },
    {
        "company_name": "Brex",
        "company_website": "https://www.brex.com/careers",
        "categories": ["global_remote", "internship_friendly"],
    },
    {
        "company_name": "Ramp",
        "company_website": "https://ramp.com/careers",
        "categories": ["global_remote", "internship_friendly"],
    },
]

_INDIA_MARKERS = (
    "india",
    "bengaluru",
    "bangalore",
    "hyderabad",
    "pune",
    "mumbai",
    "delhi",
    "noida",
    "gurugram",
    "gurgaon",
    "chennai",
    "remote",
)


async def validate_registry(
    output_path: Path,
    *,
    concurrency: int = 5,
    max_companies: int = 60,
) -> list[dict[str, Any]]:
    existing: dict[str, dict[str, Any]] = {}
    if output_path.exists():
        try:
            for item in json.loads(output_path.read_text(encoding="utf-8")):
                if isinstance(item, dict) and item.get("company_name"):
                    existing[item["company_name"]] = item
        except (OSError, json.JSONDecodeError):
            pass

    sem = asyncio.Semaphore(concurrency)
    results: list[dict[str, Any]] = list(existing.values())
    seen_boards: set[tuple[str, str]] = {
        (r["provider"], r["board_token"]) for r in results
    }

    async with create_http_client(
        ClientConfig(read_timeout=10.0, max_retries=1)
    ) as client:
        ats_adapter = ATSBoardsAdapter(
            client=client, retry_policy=RetryPolicy(ClientConfig(max_retries=1))
        )

        async def _check_one(cand: dict[str, Any]) -> None:
            cname = cand["company_name"]
            if cname in existing:
                return
            async with sem:
                with tempfile.TemporaryDirectory() as tmp:
                    try:
                        found = await discover_ats_boards(
                            cand["company_website"],
                            company_name=cname,
                            cache_root=Path(tmp),
                            client=client,
                        )
                    except (httpx.HTTPError, ValueError, OSError):
                        return
                    for row in found:
                        prov = row["provider"]
                        tok = row["board_token"]
                        if (prov, tok) in seen_boards:
                            continue
                        try:
                            jobs = await ats_adapter._fetch_board(
                                ATSBoardConfig(provider=prov, token=tok, company=cname)
                            )
                        except (httpx.HTTPError, PortalFetchError, ValueError, OSError):
                            print(f"Skipping {prov}:{tok} ({cname}) due to fetch error")
                            continue
                        seen_boards.add((prov, tok))
                        india_cnt = sum(
                            1
                            for j in jobs
                            if any(
                                m in " ".join(j.locations).lower()
                                for m in _INDIA_MARKERS
                            )
                        )
                        intern_cnt = sum(1 for j in jobs if "intern" in j.title.lower())
                        cats = list(cand.get("categories") or [])
                        if intern_cnt > 0 and "internship_friendly" not in cats:
                            cats.append("internship_friendly")
                        results.append(
                            {
                                "company_name": cname,
                                "company_website": cand["company_website"],
                                "provider": prov,
                                "board_token": tok,
                                "board_url": build_board_url(prov, tok),
                                "discovery_provenance": row["discovery_provenance"],
                                "categories": sorted(set(cats)),
                                "india_jobs_count": india_cnt,
                                "intern_jobs_count": intern_cnt,
                                "health_status": "ok" if jobs else "empty",
                                "last_verified_at": now_utc().isoformat(),
                            }
                        )
                        break

        await asyncio.gather(
            *(_check_one(c) for c in CANDIDATE_COMPANIES[:max_companies])
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    return results


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Validate curated ATS company registry"
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("src/career_scout/data/curated_ats_registry.json"),
    )
    parser.add_argument("--concurrency", type=int, default=5)
    parser.add_argument("--max-companies", type=int, default=60)
    args = parser.parse_args()
    rows = asyncio.run(
        validate_registry(
            args.output,
            concurrency=args.concurrency,
            max_companies=args.max_companies,
        )
    )
    print(f"Validated {len(rows)} ATS boards -> {args.output}")


if __name__ == "__main__":
    main()
