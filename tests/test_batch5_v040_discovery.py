"""Offline regression tests for Batch 5: Rippling/Breezy discovery, JSON-LD JobPosting, and safe sitemaps."""

from __future__ import annotations

import httpx

from career_scout.ats_discovery import (
    discover_ats_boards,
    extract_ats_from_url,
    extract_json_ld_job_postings,
    parse_safe_sitemap_urls,
)


def test_extract_rippling_and_breezy_urls() -> None:
    assert extract_ats_from_url("https://ats.rippling.com/rippling/jobs") == (
        "rippling",
        "rippling",
    )
    assert extract_ats_from_url("https://acme-co.breezy.hr/p/123-intern") == (
        "breezy",
        "acme-co",
    )


def test_extract_json_ld_job_postings_full_fields() -> None:
    html = """
    <html><head>
    <script type="application/ld+json">
    {
      "@context": "https://schema.org/",
      "@type": "JobPosting",
      "title": "Software Engineering Intern",
      "hiringOrganization": {"@type": "Organization", "name": "Acme India"},
      "jobLocation": {"@type": "Place", "address": {"addressLocality": "Bengaluru", "addressCountry": "IN"}},
      "jobLocationType": "TELECOMMUTE",
      "employmentType": "INTERN",
      "datePosted": "2026-12-18",
      "description": "<p>Build Python APIs.</p>",
      "baseSalary": {"currency": "INR", "value": {"minValue": 40000, "maxValue": 60000, "unitText": "MONTH"}},
      "url": "/jobs/intern-1"
    }
    </script>
    </head></html>
    """
    jobs = extract_json_ld_job_postings(html, base_url="https://acme.test/careers")
    assert len(jobs) == 1
    job = jobs[0]
    assert job.title == "Software Engineering Intern"
    assert job.company == "Acme India"
    assert job.locations == ["Bengaluru, IN"]
    assert job.is_remote is True
    assert job.employment_types == ["INTERN"]
    assert job.url == "https://acme.test/jobs/intern-1"
    assert job.salary_text == "INR 40000-60000 MONTH"
    assert "Build Python APIs." in (job.description or "")


def test_parse_safe_sitemap_urls_blocks_xxe_and_cross_domain() -> None:
    xxe = '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe "bad">]><urlset></urlset>'
    assert parse_safe_sitemap_urls(xxe, origin="https://acme.test") == ([], [])

    sm = """<?xml version="1.0" encoding="UTF-8"?>
    <!-- sitemap comment -->
    <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <url><loc>https://acme.test/careers/backend</loc></url>
      <url><loc>https://evil.test/careers/ssrf</loc></url>
      <url><loc>https://acme.test/about</loc></url>
    </urlset>"""
    sub, urls = parse_safe_sitemap_urls(sm, origin="https://acme.test")
    assert sub == []
    assert urls == ["https://acme.test/careers/backend"]


async def test_discover_ats_boards_via_robots_sitemap(tmp_path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        u = str(request.url)
        if u.endswith("/robots.txt"):
            return httpx.Response(
                200,
                text="User-agent: *\nAllow: /\nSitemap: https://acme.test/sitemap.xml\n",
                request=request,
            )
        if u.endswith("/sitemap.xml"):
            return httpx.Response(
                200,
                text='<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>https://acme.test/jobs/openings</loc></url></urlset>',
                request=request,
            )
        if u.endswith("/jobs/openings"):
            return httpx.Response(
                200,
                text='<a href="https://ats.rippling.com/acme-india/jobs">Apply</a>',
                request=request,
            )
        return httpx.Response(
            200, text="<html><body>No links</body></html>", request=request
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        rows = await discover_ats_boards(
            "https://acme.test/careers",
            company_name="Acme",
            cache_root=tmp_path,
            client=client,
        )
    assert len(rows) == 1
    assert rows[0]["provider"] == "rippling"
    assert rows[0]["board_token"] == "acme-india"
    assert rows[0]["discovery_provenance"] == "sitemap"
    assert rows[0]["enabled"] is False
