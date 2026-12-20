# career-scout-mcp v0.3.0 release-readiness report

**Recommendation: NO-GO.** Search recall and the release artifacts were verified, but the labeled evaluation found weak shortlist relevance and evidence gaps in eligibility. Keep the working tree available for review. The repository was never staged, committed, tagged, pushed, or published during hardening.

## Findings and fixes

- The old internship query used literal role phrases to filter candidates. It missed titles such as “Software Engineer, Intern” and “Software Engineer, Internship.” FTS5 narrowed the pool further with a literal-token AND before the post-filter could expand synonyms. The ranking benchmark was a different path. It ranked the corpus directly and could return non-intern jobs for the internship profile. The original eight rows and their item-level labels were unavailable for independent confirmation.
- Both query paths now cover the requested internship title variants. Internship evidence comes from the title or structured employment type. A full-time job that mentions running an internship program and the word “international” do not provide that evidence. Explicit internship-only profiles stop shortlisting ordinary full-time positions. Explicit management and IC target conflicts now affect eligibility.
- Local search builds positive FTS candidates from role synonyms and skill aliases, honors negative and quoted terms in the post-filter, caps candidates at 500 even at deep offsets, and paginates over accepted candidates. It uses a bounded cache scan for queries without a usable positive seed. Tests exercise both paths, including punctuation after a required phrase.
- Go requires programming context or a structured skill. C and R retain contextual matching and preserve C++, C#, and .NET boundaries. The stricter matcher can miss terse skill mentions in plain prose.
- Eligibility now considers common country exclusions, title geography, multiple explicit body clauses, and several real hiring-region phrases found in the preserved data. Work authorization and location evidence gaps remain `unknown`. Location phrases still use heuristics and the region vocabulary is finite.
- Verification updates cached listing lifecycle state independently of application verdicts. A closed listing can reopen on the same URL. Shortlists report requested slots, available ranked candidates, and verification checks. The legacy `is_live` behavior for failed distinct application checks is preserved, with the existing recognized WeWorkRemotely login exception.
- Adzuna was registered but absent from the normal search and health source selection. Both now include it only when both credential variables are set. No credentialed request was run. Optional browser adapters remain opt-in.
- ATS discovery declines pages when robots policy is unavailable, enforces policy on followed same-origin paths, and can recognize an ATS redirect without fetching across origins. Oversized documents are discarded. ATS feeds validate the destination on each attempt. Personio rejects a parsed DOCTYPE in addition to its raw-byte check, covering declarations in alternate XML encodings.

## Corpus methodology and results

The preserved 2,120-posting corpus was read via SQLite's immutable read-only URI. The four scenarios are Entry-level SWE India, Python Backend Developer, DevOps & Cloud Engineer, and CS Internship Candidate. Both ranking runs used the recorded snapshot time, 30-day recency setting, default minimum score, and the same inputs. The v0.2.0 implementation came from the existing tag in a temporary checkout. Query relevance judges the posting's software internship intent independently of geography and work authorization. Ranking relevance judges role, skill and career-level fit. One reviewer labeled results against that rubric. Ambiguous rows count as returned and receive no relevance credit. Empty slots receive no relevance credit in fixed-slot precision.

| Metric | Result |
|---|---:|
| Precision among returned Top 5 | 9/15 (60.0%) |
| Fixed-slot Precision@5 | 9/20 (45.0%) |
| Top 5 completeness | 15/20 (75.0%) |
| Precision among returned Top 10 | 14/30 (46.7%) |
| Fixed-slot Precision@10 | 14/40 (35.0%) |
| Top 10 completeness | 30/40 (75.0%) |
| Precision among returned Top 20 | 25/50 (50.0%) |
| Fixed-slot Precision@20 | 25/80 (31.3%) |
| Top 20 completeness | 50/80 (62.5%) |

| Profile | v0.2.0 ranked | v0.3.0 ranked | Slots returned @5 / @10 / @20 |
|---|---:|---:|---:|
| Entry-level SWE India | 14 | 10 | 5 / 10 / 10 |
| Python Backend Developer | 46 | 26 | 5 / 10 / 20 |
| DevOps & Cloud Engineer | 76 | 50 | 5 / 10 / 20 |
| CS Internship Candidate | 31 | 0 | 0 / 0 / 0 |

At Top 5, Top 10 and Top 20 there were 1, 5 and 7 ambiguous relevance judgments, and 9, 17 and 30 returned rows with unknown product eligibility. The numbers of unfilled slots were 5, 10 and 30. One profile had insufficient results at Top 5 and Top 10, and two at Top 20. No rows classified as explicitly incompatible by the engine leaked into these shortlists. That invariant does not establish that the engine recognized every real geographic restriction.

The provisional 35/37, 35/40 and 37/40 arithmetic is 94.6%, 87.5% and 92.5%, respectively. The underlying final judgments were unavailable. The provisional 19/20 Top 5 is likewise unconfirmed. The fresh judgments and original denominator choices are recorded in [corpus judgments](../benchmarks/release-v030-corpus-judgments.json). The separate title-based internship pool contains 74 postings and carries explicit labels for each row. Of 44 clearly relevant postings, all 44 were retrieved in both the v0.2.0 and final runs. The v0.2.0 matcher retrieved 20 of 23 clearly irrelevant rows and all seven ambiguous cases inside that pool. The final matcher retrieved zero of those 23 irrelevant rows and zero of the seven ambiguous rows. This gives 0 measured false negatives and 0 false positives within the judged, clear-label pool. Rows outside the pool were not exhaustively labeled. The full-corpus count fell from 1,734 to 44, which is a count change only.

Among the 44 relevant internship query matches, the internship profile's ranking assessed 27 as incompatible, 16 as unknown, and one as eligible by its available evidence. The latter 17 fell below the default minimum score of 40. A rank-only run under the strict internship constraint also returned zero. The original zero query matches therefore hid a retrieval problem, while the current zero shortlist records a distinct eligibility and scoring shortage.

## Performance

The original 1,450 → 1,261 ms/profile observation corresponds to 13.0% lower elapsed time. The fresh paired benchmark used the same corpus, Python executable, fixed evaluation time, four profiles and three repeated process-CPU measurements for each revision. The median was 1,555 ms/profile for the v0.2.0 tag and 1,438 ms/profile for the final tree, about 7.5% lower in this run. Individual measurements were 1,509 / 1,555 / 1,558 ms and 1,569 / 1,438 / 1,340 ms respectively, so treat the magnitude as approximate. Cumulative profiling points to eligibility prose scans, skill scoring, and Pydantic construction/validation. The geography scanner uses a compiled hiring-context precheck before scanning longer descriptions. No ranking constraints were removed for speed.

Full-corpus query counts for the current run were 44 for Software Engineering Intern, 338 for Software Engineer, 98 for Go, and 58 for C. Baseline counts were 1,734, 1,109, 1,340, and 2,120 respectively. Only the reviewed internship pool supports a claim about relevance.

## Independent labeled holdout

The 12 authored postings are separate from the preserved corpus and earlier synthetic regression fixtures. Labels were set before running the evaluation, which distinguishes realistic held-out examples from implementation tests. These are single-reviewer synthetic relevance judgments, not a representative sample of live job boards.

- 6 relevant, 4 irrelevant, 2 ambiguous. The search returned 7 rows including 4 true positives, 1 false positive, and 2 ambiguous rows. It missed 2 relevant rows and rejected 3 irrelevant rows. Clear-label precision was 4/5 (80.0%) and recall was 4/6 (66.7%); strict precision among all returns was 4/7 (57.1%).
- Misses were a backend developer university placement and a summer intern doing API tooling. The false positive was a power-grid engineering internship. The examples were kept unchanged after measurement.
- Eligibility matched all 12 holdout labels, including two unknowns and four incompatible cases. This covers examples of eligibility semantics and is not an estimate of live eligibility accuracy.

Run `python benchmarks/evaluate_holdout.py` with the package installed, or set `PYTHONPATH=src` for the working tree. [Labeled holdout](../benchmarks/release-v030-holdout.json)

## Bounded live verification

One first-listed public job was attempted per successful provider feed. No retries, requests to credentialed APIs, browser fallback, or submissions were used. Feed calls and per-listing verification had deadlines and concurrency was three. Nine of eleven provider slots returned listings. Lever and Himalayas timed out. This design is descriptive and supplies no comparison against the earlier 24-job sample.

| Metric | Result across 9 listing attempts |
|---|---:|
| Confirmed-live listings | 8/9 (88.9%) |
| Accessible applications | 6/9 (66.7%) |
| Application login required | 0/9 |
| Listing blocked | 0/9 |
| Application blocked | 1/9 (11.1%) |
| SPA-unverifiable | 0/9 |
| Confirmed closed | 0/9 |
| Insufficient listing evidence | 1/9 (11.1%) |
| Application unknown / not provided | 1/9 each |

The provider-balanced sample filled 9/11 attempted slots, with 8/11 live listings and 6/11 actionable application paths. Median verification latency was 888 ms, range 162–2,043 ms. Total elapsed time including feed calls and failures was 16.27 s. On WeWorkRemotely the sampled listing was live and the distinct application page blocked. Hirist returned insufficient evidence. Arbeitnow, Greenhouse, Ashby, Workable, Recruitee, and Personio produced live listings with accessible apply paths. SmartRecruiters produced one live listing without a separately verifiable application path. Its public Posting API worked in this bounded rerun. [Probe verdicts](../benchmarks/release-v030-live.json)

Workable uses the published-job hosted widget. Recruitee uses publicly visible hosted offers, distinct from its authenticated Careers Site API. Personio's employer needs an enabled XML feed. Adzuna requires an app ID and key, and its disabled and configured behaviors were fixture-tested. [Workable public-job access](https://help.workable.com/hc/en-us/articles/115012771647-Using-the-Workable-API-to-create-a-careers-page) · [SmartRecruiters endpoint access](https://developers.smartrecruiters.com/docs/customer-overview) · [Recruitee career-site integration](https://support.recruitee.com/en/articles/1066286-show-your-jobs-on-your-own-website) · [Adzuna API](https://developer.adzuna.com/overview)

## SQLite and network security

Migration DDL and `user_version` advance in one transaction. Synthetic tests inject a failure after migration DDL, confirm rollback, reopen twice, and check jobs, profiles, applications, application events, and seen URL history. Discovered ATS entries deduplicate by provider/token and begin disabled. Synthetic lifecycle tests cover closure, temporary failure, same-URL reopening, different-URL repost detection, stale verification updates, and read-only observation counters. `closed_at` represents current recorded closure. Change events maintain closure history.

Application and listing URLs are validated at fetch time. Redirects are checked before each actual HTTP hop. Discovery also checks robots.txt, validates followed destinations, and treats JSON-LD links as data for provider recognition. No sitemap is fetched. ATS feed endpoints are constructed from recognized providers and validated tokens. Discovery bounds the page count, redirects, response bytes, and read inactivity; HTTP verification caps redirect hops and response bytes. SmartRecruiters pagination is bounded. Personio prohibits entity resolution and external DTD loading or network access. Synthetic error, redirect, XML, and streaming fixtures exercised the guards.

The DNS check and connection still use separate resolutions. If the hostname's answer changes between them, a public validation result can be followed by a connection to an unapproved address. Verification including application redirects, discovery including robots.txt, and prevalidated ATS connections share this exposure. An HTTPX custom transport is a supported extension point but resolving once and maintaining TLS hostname checks, SNI, pooling and redirect semantics requires a different transport implementation and testing. A post-connect check comes too late for this boundary. The deployment mitigation is enforced egress isolation by IP for IPv4 and IPv6, including metadata endpoints and private ranges. An outbound proxy is suitable when it enforces destination policy at connection time and direct outbound access is denied. Optional browser redirects also require that network boundary. [OWASP SSRF guidance](https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Request_Forgery_Prevention_Cheat_Sheet.html) · [HTTPX transport API](https://www.python-httpx.org/advanced/transports/)

## Packaging, checks, and MCP

- The network-isolated regression suite passed **307 tests**, with two pre-existing E2E tests deselected. Ruff and `git diff --check` passed. The suite includes stdio integration, source and verification fixtures, migration, lifecycle, and defensive URL tests.
- `src/career_scout/__init__.py` is the Hatch version source. It and the installed wheel distribution both report `0.3.0`. The trusted configured index supplied the missing editable-build requirement. `uv lock --offline --check` passes. The lockfile moves the five existing browser stack entries behind the already-declared browser extra and adds the extra metadata. No runtime package versions moved and no runtime requirements were added.
- The finalized wheel contains 36 files and the sdist 84. Both include the LICENSE. Package inspection found no unexpected credential patterns, personal databases, caches, or benchmark artifacts. The review and benchmark files are excluded from the source distribution.
- A clean temporary venv was populated with only verified locked runtime distribution files from the existing local installation, then the release wheel was installed offline. A fresh resolver-based installation could not complete offline because the locked lxml wheel was missing from the uv download cache. This local-file verification demonstrated import, installed metadata, and stdio without browser modules. The wheel advertises five browser-only requirements under the `browser` extra.
- Installed stdio enumerated 16 tools with output schemas, three static resources and one resource template, and three prompts. Tool context stays out of client input schemas. `manage_ats_boards` advertises a state-changing, nondestructive, non-idempotent, open-world tool. `list` and missing-`company_url` structured responses worked through the installed MCP protocol. AppContext, DB initialization, tracked application round-trips, and clean process exit are covered by the offline suite. A catalog comparison against v0.2.0 found all 15 legacy names and input schemas identical. The output schemas changed for find_jobs_for_resume, rank_jobs_tool, and verify_jobs_tool through additive result fields.
- Build output lives under `/tmp/career-scout-v030-release/`. Existing checkout distribution metadata was left alone; the isolated installation is the packaging evidence.

## Proposed commit groups

The parent commits include v0.2.0's release state and a test repair. Several provisional batches depend on intersecting edits in `server.py`, `rank.py`, `models.py`, `sqlite_store.py`, and `ats_boards.py`. Use one implementation commit for the integrated code rather than staging those shared files into unrelated batch commits. Whole-file staging of the groups below is feasible and has no file overlap.

1. **feat: integrate v0.3.0 search, eligibility, verification and source changes**. All `src/career_scout/` implementation files except `__init__.py`, plus all modified and new test files. This keeps tool schema changes, ranking, lifecycle writes, adapters, and regression tests together.
2. **build: prepare v0.3.0 package metadata**. `src/career_scout/__init__.py`, `pyproject.toml`, and `uv.lock`.
3. **docs: record v0.3.0 behavior and measured release gates**. `README.md`, `CHANGELOG.md`, this report and the files under `benchmarks/`.

Draft user-facing release notes are in [CHANGELOG.md](../CHANGELOG.md). The working tree contains the provisional implementation and hardening changes. No release refs or Git index changes were made.

## Handoff for Agy or Codex

Start with the confirmed blockers above and the saved corpus/holdout labels. Investigate internship role ambiguity and the shortage with additional independently labeled postings before revising matcher behavior or thresholds. Measure each adjustment against fresh evidence and preserve the cases above as a fixed comparison set. Preserve unknown eligibility when the posting leaves location or work authorization unresolved. Treat any deployment that accepts untrusted URLs without enforced egress isolation as out of scope for a release recommendation. The bounded live sample confirms public SmartRecruiters access but leaves the attempted Lever and Himalayas probes unresolved. A resolver-based clean install still needs the exact locked lxml wheel available.


## Final Git inventory

19 tracked files are modified and 14 files are untracked. The index is clean. HEAD is `4c825a9` and the only local release tag remains `v0.2.0`.

- Release metadata and guidance include `CHANGELOG.md`, `README.md`, `pyproject.toml`, `uv.lock`, and `src/career_scout/__init__.py`.
- Changed source files include `models.py`, `rank.py`, `server.py`, `skills.py`, `sqlite_store.py`, `verify.py`, `ats_discovery.py`, and adapter modules for Adzuna, ATS boards, Himalayas, WeWorkRemotely, and adapter registration.
- The suite includes four updated surface-count test modules, six provisional batch suites, and the release regression suite. The four benchmark files contain the holdout evaluator, holdout labels, corpus judgments, and raw bounded live verdicts.
