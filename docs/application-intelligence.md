# Application intelligence

Application intelligence turns a candidate document and a job description into
traceable preparation material. It runs locally, never submits an application,
and never changes a profile or an application status.

## Design

New code lives in `src/career_scout/appintel/` and extends the existing
resume, skill, application-tracking and semantic infrastructure instead of
competing with it.

| Module | Responsibility |
|---|---|
| `models.py` | Evidence, source references, partial dates, employment periods and union totals |
| `resume_ingest.py` | Bounded local document reading and structured evidence extraction |
| `requirements.py` | Deterministic job-requirement extraction |
| `matching.py` | Requirement-to-evidence mapping with conservative statuses |
| `readiness.py` | Explainable readiness components and checklist |
| `diagnostics.py` | ATS-oriented document observations and recommendations |
| `tailoring.py` | Evidence-based tailoring plan |
| `cover_letter.py` | Deterministic draft and structured writing context |
| `bundle.py` | Safe, bounded bundle export |
| `interview.py` | Practice topics, questions and STAR templates |
| `outcomes.py` | Application outcome analytics with explicit denominators |
| `semantic.py` | Optional local semantic hints |
| `service.py` | Orchestration, persistence and public operations |

## Evidence model

Every claim is an `Evidence` record with:

- a deterministic `evidence_id` derived from kind, value and source location;
- a `kind` (skill, experience, education, certification, project, achievement,
  metric, contact, summary, unknown);
- a `status`: `explicit`, `user_confirmed`, `inferred`, `ambiguous` or
  `unknown`;
- a `SourceRef` with section and 1-based line range;
- a short excerpt and structured metadata.

Nothing is invented. Employment durations are `inferred` from dates, and
partial dates produce a minimum/estimate/maximum range. Overlapping roles are
merged into one month interval so experience is never double-counted. A hard
experience cutoff is only treated as incompatible when even the maximum
plausible duration is below it.

## Resume formats

| Format | Support |
|---|---|
| `.txt`, `.md`, `.markdown` | Built in |
| `.json` | Built in (structured resume objects) |
| `.pdf`, `.docx` | Optional, through the existing markitdown bridge |

PDF/DOCX conversion requires the optional markitdown installation already used
by `parse_resume`; it is not a mandatory dependency. Scanned PDFs are reported
as such and are not OCRed.

## Requirement matching

Requirements distinguish mandatory, preferred and ambiguous wording, and
separate skill relevance from hard eligibility. Alternative groups such as
"Python or Java" require one alternative, not both. Related technologies are
never treated as equivalent.

| Status | Meaning |
|---|---|
| `matched` | Explicit or user-confirmed evidence satisfies the requirement |
| `partially_matched` | Some alternative groups or some uncertainty |
| `confirmed_missing` | Reserved for explicit contradiction; never used for mere absence |
| `unknown` | No evidence was found; this is not absence |
| `explicitly_incompatible` | Candidate evidence contradicts an explicit hard requirement |

Hard eligibility is limited to explicit experience minimums, work
authorization and geographic restrictions. Semantic hints cannot change a
status or clear a hard conflict.

## Readiness

Readiness exposes every component as numerator, denominator, ratio,
explanation, assumptions and missing-data note. Unknown requirements stay in
the denominator and count as uncovered. The report is explicitly **not** a
hiring probability, an ATS acceptance probability, or a guaranteed interview.
High skill similarity cannot override an explicit incompatibility: the priority
becomes `blocked`.

## Diagnostics

Diagnostics separate what was actually observed in the parsed document
(`observation`) from general advice (`recommendation`). Checks include section
headings, date-format consistency, duplicate content, keyword repetition,
unclear project descriptions, unsupported or ambiguous claims, contact
completeness (reported as booleans only), machine readability, and requirement
coverage. There is no claim of compatibility with any ATS vendor.

## Tailoring and documents

The tailoring plan selects, reorders and highlights existing evidence. It
preserves employers, dates, titles, qualifications and metrics, and its
comparison field reports `facts_changed: 0`. Cover letters are deterministic
templates with placeholders for unknown motivation, and every factual sentence
is tied to evidence IDs. Client-generated text is an unverified draft until the
candidate reviews it.

Bundles contain the selected resume text (redacted), requirement matching
(Markdown/JSON/CSV), readiness, diagnostics, tailoring plan, cover letter and
writing context, interview preparation, evidence references and unresolved
questions. Export is bounded, atomic, private (0600 files in a 0700 directory),
refuses symlink targets, and neutralises CSV formula injection. ZIP entries are
flat and sanitised.

## Interview preparation

The kit contains technical topics, generic practice questions, project
discussion prompts, behavioural prompts, a STAR template and gap/clarification
questions. Generated questions are labelled as practice and are **not** actual
company questions. The kit never fabricates answers or a company process.

## Application outcomes

Rates state their numerator and denominator. A rejection counts as a response;
silence does not. Pending applications are censored, not failed. Time to first
response uses only responded applications with a known application date.
Follow-up and resume-version comparisons are descriptive and reported only when
the sample is large enough; no causal claim is made and no version is said to
guarantee a better outcome.

## Optional semantic matching

When `CAREER_SCOUT_SEMANTIC=1` and the pinned local model is already prepared,
requirement and evidence texts are embedded in memory with the existing BGE
backend. There is no model download, no remote inference and no persistent
candidate embedding. Similarity produces a hint only. When the backend is
unavailable the deterministic result is returned unchanged.

## MCP tools

Six additive tools (all 27 v0.7.0 tools are preserved):

- `manage_resume_versions`
- `analyze_application_fit`
- `diagnose_and_plan_resume`
- `prepare_application_documents`
- `prepare_interview_kit`
- `summarize_application_outcomes`

## CLI

```bash
career-scout-mcp resume import resume.md --activate
career-scout-mcp resume list
career-scout-mcp resume inspect --id 1 --kind experience
career-scout-mcp resume select 1
career-scout-mcp resume compare 1 2
career-scout-mcp resume remove 2 --yes
career-scout-mcp resume preparations
career-scout-mcp resume remove-preparation 1 --yes
career-scout-mcp apply fit --job-file job.txt
career-scout-mcp apply diagnose --job-url https://jobs.example/1
career-scout-mcp apply tailor --job-file job.txt --output ./bundle
career-scout-mcp apply bundle --job-file job.txt --output ./bundle
career-scout-mcp apply cover-letter --job-file job.txt
career-scout-mcp apply interview --job-file job.txt
career-scout-mcp apply outcomes --days 90
```

## Limitations

- Extraction is heuristic and optimised for common single-column resume
  layouts; unusual layouts may lose structure (reported as warnings).
- Annotations in the evaluation are the author's, not an independent human
  review.
- Semantic matching is experimental and opt-in.
- Readiness, diagnostics and outcome analytics are decision aids, not
  predictions of hiring.
