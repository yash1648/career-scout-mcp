# Portal Reconnaissance — measured, not assumed

Every claim below was **executed and observed** on 2026-10-18. This file exists so the
adapters are built against reality instead of assumptions. Where a portal fails, say so
in code — never return an empty list that looks like "no jobs found".

## Working sources

| # | Source | Endpoint / method | Fields | Date field | Volume seen |
|---|---|---|---|---|---|
| 1 | Remotive | `GET https://remotive.com/api/remote-jobs` | `jobs[].{title, company_name, candidate_required_location, url, category, tags[]}` | `publication_date` | 29 |
| 2 | Arbeitnow | `GET https://www.arbeitnow.com/api/job-board-api` | `data[].{title, company_name, location, url, job_types[], tags[]}` | `created_at` (unix) | 100 |
| 3 | Jobicy | `GET https://jobicy.com/api/v2/remote-jobs?count=100` | `jobs[].{jobTitle, companyName, jobGeo, url, jobIndustry[], jobLevel}` | `pubDate` | 100 |
| 4 | RemoteOK | `GET https://remoteok.com/api` | list; **first element is a legal notice** — skip entries lacking `position` | `date` | 283 |
| 5 | Himalayas | `GET https://himalayas.app/jobs/api?limit=20&offset=N` | `jobs[].{title, companyName, seniority[], locationRestrictions[], timezoneRestrictions[], employmentType, minSalary, maxSalary, currency, applicationLink, guid}` | `pubDate` (unix) | 20/page, cursor paging, `totalCount` 126,998 |
| 6 | Freshersworld | `GET https://www.freshersworld.com/jobs/jobsearch/<slug>-jobs` | HTML cards (below) | `Posted: N days ago` | 387 unique |
| 7 | Hirist | `GET https://www.hirist.tech/search/<slug>` | HTML/markdown cards (below) | `Posted N days ago` | 252 unique |
| 8 | Exa | hosted MCP `https://mcp.exa.ai/mcp`, used via `mcporter call exa.web_search_exa` | `title, url, published (often absent), highlights` | `published`, unreliable | 16 leads |
| 9 | OpenCLI browser | `opencli browser --session <s> open <url>` + `eval "document.body.innerText"` | rendered text | from page text | bypassed simplyhired 403 |

**Himalayas hard cap:** `limit` is ignored above 20. Paging is `nextCursor`. Do not build a
"fetch 500 jobs" path against it — the yield is poor.

**Exa has no date filter parameter.** Recency must come from the page or be marked unknown.

## Blocked — do not retry without new information

| Source | Failure mode | Exact error |
|---|---|---|
| `opencli linkedin search` | needs signed-in session | `AUTH_REQUIRED`, exitCode 77 |
| `opencli indeed search` | DOM never exposes markers | `COMMAND_EXEC` "did not expose result or empty-state markers within 15s" |
| Naukri via Jina Reader | anonymous access banned | `403 AbuseAlleviationError` |
| jobboard.co.in, foundit.in, bayt.com | blocked **even in a real browser** | "Sorry, you have been blocked" (683-char page) |
| internshala search pages | JS-only shell | HTTP 200 but 0 keyword hits; **detail** pages do work |
| weworkremotely RSS | no relevant content | HTTP 200, 0 keyword hits |
| timesjobs | connection failure | curl exit 000 |
| schema.org JSON-LD on India boards | absent | 0 `JobPosting` objects on hirist + freshersworld |

Public **LinkedIn job view** pages (`in.linkedin.com/jobs/view/...`) *do* return 200 — only
`search` is gated.

**OpenCLI adapter coverage:** no naukri / hirist / instahyre / wellfound / glassdoor /
internshala adapters exist among the 1,288 installed. Discover with `opencli list <query>`.

## HTML card structures (no JSON-LD available)

**Freshersworld** (`/jobs/<slug>-<id>`; the slug itself encodes title+location+company):
- company element: class containing `comp`
- `class="desc"` — dated description block
- `class="ago-text"` — `Posted: N days ago`

**Hirist** (`https://www.hirist.tech/j/<slug>-<id>`):
- search cards expose: experience range, location, skill tags, `Posted N days ago`, job URL
- location slugs: `/search/java-jobs-in-{pune,mumbai,bangalore,nashik}`; paging `?page=N`
- vacancy counts per slug: pune 475, mumbai 1632, bangalore 391, nashik 97, java 1353
- **detail pages are client-rendered with empty embedded data → require the browser**

## Verification rule — learned the hard way

> The first verifier reported **8 dead Hirist pages as LIVE** because it tested
> `len(body) > 300` and cheerfully accepted a 403 JSON error body.

A listing is LIVE only when **both** hold:
1. expected tokens (title and/or company) appear in the rendered/extracted text, **and**
2. no block marker is present:
   `you have been blocked`, `403`, `cf-error`, `Just a moment`, `captcha`,
   `Attention Required`, `Access Denied`, `enable JavaScript`

Never use HTTP status or response length alone. Never let an unverifiable listing reach the
ranked output as if it were confirmed.

## Fit-signal evidence

Experience band must be **parsed from the body**, never inferred from the title:

| Listing | Title implied | Body actually said |
|---|---|---|
| Josh Software (Pune) | "Backend Developer Java (Microservices)" | **4–5 years** |
| NTT Data (Pune) | "Java Backend Developer" | **5–8 years** |
| Zensar (Pune) | "Java Backend Developers" | **0–3 years**, ₹5 lakh on-page |
| AutomationEdge (Pune) | "Java Developer – Fresher" | fresher ✅ |

Titles are unreliable in both directions. Also note aggregator domains that ARE readable and
frequently carry reposts worth harvesting: `jobfound.org`, `tymblhub.com`, `riseflake.com`,
`myinternships.in`, `internshala.com/job/detail/*`.

## Browser dependency

`opencli browser` requires Chromium running with the OpenCLI extension connected. The daemon
lives on `127.0.0.1:19825`. With 2+ browser contexts attached, the bare `/status` endpoint
reports `extensionConnected:false` at the top level while every entry in `profiles[]` is
connected — **query per context**, or the browser path looks broken when it is not.
