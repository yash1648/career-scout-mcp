"""Service layer wiring resume evidence, matching, preparation and persistence.

The functions here are pure orchestration: they never fetch the network, never
submit an application, and never modify an application status. Mutations are
limited to explicit resume-version management and explicit bundle exports.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from career_scout.appintel.bundle import (
    BundleError,
    csv_text,
    export_bundle,
)
from career_scout.appintel.cover_letter import CoverLetterDraft, build_cover_letter
from career_scout.appintel.diagnostics import DiagnosticReport, diagnose_resume
from career_scout.appintel.interview import InterviewKit, build_interview_kit
from career_scout.appintel.matching import MatchReport, match_requirements
from career_scout.appintel.models import (
    EmploymentPeriod,
    Evidence,
    ExtractedResume,
    SourceRef,
    merge_employment_periods,
)
from career_scout.appintel.outcomes import OutcomeAnalytics
from career_scout.appintel.outcomes import analyze_outcomes as compute_outcomes
from career_scout.appintel.readiness import ReadinessReport, build_readiness
from career_scout.appintel.requirements import (
    MAX_JOB_TEXT_CHARS,
    Requirement,
    extract_requirements,
)
from career_scout.appintel.resume_ingest import ResumeIngestError, ingest_resume
from career_scout.appintel.semantic import semantic_hints
from career_scout.appintel.tailoring import TailoringPlan, build_tailoring_plan
from career_scout.sqlite_store import get_sqlite_store
from career_scout.store import (
    find_job_by_url,
    list_all_application_events,
    list_applications,
    resolve_cache_root,
)

MAX_BUNDLE_RESUME_CHARS = 100_000
MAX_REQUIREMENTS = 200


class AppIntelError(Exception):
    """A user-facing failure with a stable code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}


@dataclass
class JobInput:
    text: str
    title: str = ""
    company: str = ""
    url: str = ""
    source: str = ""


def _root(root: Path | None) -> Path:
    return Path(root) if root is not None else resolve_cache_root()


def _today(today: date | None) -> date:
    return today or datetime.now(UTC).date()


def _job_text_from_posting(job: Any) -> str:
    parts = [
        job.title,
        job.company or "",
        " ".join(job.locations),
        " ".join(job.employment_types),
        " ".join(job.seniority_levels),
        job.description or "",
        ("Skills: " + ", ".join(job.skill_hints)) if job.skill_hints else "",
    ]
    return "\n".join(part for part in parts if part).strip()


def _resolve_job(
    root: Path,
    *,
    job_url: str | None,
    job_description: str | None,
) -> JobInput:
    if job_url:
        job = find_job_by_url(job_url, root=root)
        if job is None:
            raise AppIntelError(
                "JOB_NOT_FOUND",
                "No cached job matches that URL. Save it first or pass text.",
            )
        return JobInput(
            text=_job_text_from_posting(job)[:MAX_JOB_TEXT_CHARS],
            title=job.title,
            company=job.company or "",
            url=job.canonical_url,
            source=job.source,
        )
    text = (job_description or "").strip()
    if not text:
        raise AppIntelError(
            "JOB_REQUIRED", "Provide a cached job_url or explicit job_description text."
        )
    if len(text) > MAX_JOB_TEXT_CHARS:
        text = text[:MAX_JOB_TEXT_CHARS]
    return JobInput(text=text)


def _resume_from_rows(
    document: dict[str, Any], evidence_rows: list[dict[str, Any]]
) -> ExtractedResume:
    metadata = document.get("metadata") or {}
    evidence = [
        Evidence(
            evidence_id=row["evidence_id"],
            kind=row["kind"],
            value=row["value"],
            status=row["status"],
            source=SourceRef(
                section=row["source"]["section"],
                line_start=int(row["source"]["line_start"]),
                line_end=int(row["source"]["line_end"]),
            ),
            excerpt=row["excerpt"],
            metadata=row["metadata"],
        )
        for row in evidence_rows
    ]
    employments = [
        EmploymentPeriod.from_dict(item)
        for item in metadata.get("employments") or []
        if isinstance(item, dict)
    ]
    return ExtractedResume(
        format=document["format"],
        text_sha256=document["text_sha256"],
        text_chars=document["text_chars"],
        evidence=evidence,
        employments=employments,
        warnings=list(document.get("warnings") or []),
        contact_flags=dict(metadata.get("contact_flags") or {}),
        truncated=bool(metadata.get("truncated")),
        text=document.get("text") or "",
        sections=list(metadata.get("sections") or []),
        source_sha256=document["content_sha256"],
    )


def _load_resume(
    resume_id: int | None, *, root: Path
) -> tuple[dict[str, Any], ExtractedResume]:
    store = get_sqlite_store(root)
    document = (
        store.get_resume_document(resume_id)
        if resume_id is not None
        else store.get_active_resume_document()
    )
    if document is None:
        raise AppIntelError(
            "NO_RESUME",
            "No resume version is selected. Import one or pass resume_id.",
        )
    rows = store.list_resume_evidence(int(document["id"]))
    return document, _resume_from_rows(document, rows)


def _metadata(extracted: ExtractedResume, today: date) -> dict[str, Any]:
    return {
        "contact_flags": dict(extracted.contact_flags),
        "sections": list(extracted.sections),
        "truncated": extracted.truncated,
        "employments": [p.to_dict(today) for p in extracted.employments],
    }


def _resume_label(document: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": document["id"],
        "display_name": document["display_name"],
        "format": document["format"],
        "is_active": document["is_active"],
        "imported_at": document["imported_at"],
        "content_sha256": document["content_sha256"],
        "text_chars": document["text_chars"],
    }


# --------------------------------------------------------------------------------------
# Batch 3: resume versions
# --------------------------------------------------------------------------------------


def import_resume(
    path: str,
    *,
    root: Path | None = None,
    display_name: str | None = None,
    activate: bool = False,
    replace: bool = False,
    today: date | None = None,
) -> dict[str, Any]:
    root = _root(root)
    day = _today(today)
    try:
        extracted = ingest_resume(path, today=day)
    except ResumeIngestError as exc:
        raise AppIntelError(exc.code, exc.message) from exc
    store = get_sqlite_store(root)
    digest = extracted.source_sha256 or extracted.text_sha256
    existing = store.find_resume_by_digest(digest)
    if existing is not None and not replace:
        return {
            "success": True,
            "duplicate": True,
            "document": _resume_label(existing),
            "message": (
                "Identical content is already imported; nothing was overwritten. "
                "Pass replace=true to re-import explicitly."
            ),
        }
    if existing is not None and replace:
        store.delete_resume_document(int(existing["id"]))
    document, created = store.save_resume_document(
        content_sha256=digest,
        display_name=(display_name or Path(path).name)[:200],
        document_format=extracted.format,
        text=extracted.text,
        text_sha256=extracted.text_sha256,
        text_chars=extracted.text_chars,
        warnings=list(extracted.warnings),
        metadata=_metadata(extracted, day),
        evidence=[ev.to_dict() for ev in extracted.evidence],
        source_path=None,
        activate=activate,
    )
    return {
        "success": True,
        "duplicate": not created,
        "document": _resume_label(document),
        "evidence_count": len(extracted.evidence),
        "warnings": list(extracted.warnings),
        "retention": (
            "Extracted text and evidence are stored in SQLite; the original file "
            "bytes are not copied. Removing the version deletes its text and "
            "evidence, but SQLite backups and WAL files may retain copies until "
            "they are rotated, and secure erasure cannot be guaranteed on SSDs."
        ),
    }


def list_resumes(*, root: Path | None = None) -> dict[str, Any]:
    store = get_sqlite_store(_root(root))
    documents = store.list_resume_documents()
    return {
        "success": True,
        "count": len(documents),
        "documents": documents,
    }


def inspect_resume(
    resume_id: int | None = None,
    *,
    root: Path | None = None,
    kind: str | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    root = _root(root)
    document, resume = _load_resume(resume_id, root=root)
    day = _today(today)
    evidence = resume.evidence
    if kind:
        evidence = [ev for ev in evidence if ev.kind == kind]
    return {
        "success": True,
        "document": _resume_label(document),
        "sections": list(resume.sections),
        "warnings": list(resume.warnings),
        "contact_flags": dict(resume.contact_flags),
        "evidence": [ev.to_dict() for ev in evidence],
        "employment_totals": (
            merge_employment_periods(resume.employments, today=day).to_dict()
            if resume.employments
            else None
        ),
        "truncated": resume.truncated,
    }


def select_resume(resume_id: int, *, root: Path | None = None) -> dict[str, Any]:
    store = get_sqlite_store(_root(root))
    if not store.set_active_resume_document(resume_id):
        raise AppIntelError("RESUME_NOT_FOUND", "No resume version has that id.")
    return {
        "success": True,
        "active": store.get_active_resume_document(include_text=False),
    }


def compare_resumes(
    first_id: int,
    second_id: int,
    *,
    root: Path | None = None,
) -> dict[str, Any]:
    store = get_sqlite_store(_root(root))
    first = store.get_resume_document(first_id, include_text=False)
    second = store.get_resume_document(second_id, include_text=False)
    if first is None or second is None:
        raise AppIntelError("RESUME_NOT_FOUND", "Both resume ids must exist.")
    first_ev = {row["evidence_id"]: row for row in store.list_resume_evidence(first_id)}
    second_ev = {
        row["evidence_id"]: row for row in store.list_resume_evidence(second_id)
    }
    added = sorted(set(second_ev) - set(first_ev))
    removed = sorted(set(first_ev) - set(second_ev))
    changed = sorted(
        key
        for key in set(first_ev) & set(second_ev)
        if first_ev[key]["value"] != second_ev[key]["value"]
        or first_ev[key]["status"] != second_ev[key]["status"]
    )
    return {
        "success": True,
        "first": _resume_label(first),
        "second": _resume_label(second),
        "same_content": first["content_sha256"] == second["content_sha256"],
        "counts": {
            "first_evidence": len(first_ev),
            "second_evidence": len(second_ev),
            "added": len(added),
            "removed": len(removed),
            "changed": len(changed),
            "common": len(set(first_ev) & set(second_ev)),
        },
        "added": added[:100],
        "removed": removed[:100],
        "changed": changed[:100],
    }


def remove_resume(
    resume_id: int, *, root: Path | None = None, confirm: bool = False
) -> dict[str, Any]:
    if not confirm:
        raise AppIntelError(
            "CONFIRMATION_REQUIRED",
            "Deleting a resume version removes its evidence. Pass confirm=true.",
        )
    store = get_sqlite_store(_root(root))
    deleted = store.delete_resume_document(resume_id)
    if not deleted:
        raise AppIntelError("RESUME_NOT_FOUND", "No resume version has that id.")
    return {
        "success": True,
        "deleted_id": resume_id,
        "retention": (
            "Evidence and stored text for this version were deleted. Application "
            "history is kept. SQLite backups, WAL/SHM files and filesystem "
            "journals may retain copies until rotated; secure erasure on SSDs "
            "cannot be guaranteed."
        ),
    }


def list_preparations(*, root: Path | None = None, limit: int = 50) -> dict[str, Any]:
    """List retained preparation records (manifest only, no resume excerpts)."""
    store = get_sqlite_store(_root(root))
    records = store.list_application_preparations(limit=limit)
    return {"success": True, "count": len(records), "preparations": records}


def remove_preparation(
    preparation_id: int, *, root: Path | None = None, confirm: bool = False
) -> dict[str, Any]:
    if not confirm:
        raise AppIntelError(
            "CONFIRMATION_REQUIRED",
            "Removing preparation history is explicit. Pass confirm=true.",
        )
    store = get_sqlite_store(_root(root))
    if not store.delete_application_preparation(preparation_id):
        raise AppIntelError("PREPARATION_NOT_FOUND", "No preparation has that id.")
    return {"success": True, "deleted_id": preparation_id}


def confirm_evidence(
    evidence_ids: list[str],
    *,
    resume_id: int | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    root = _root(root)
    document, _resume = _load_resume(resume_id, root=root)
    store = get_sqlite_store(root)
    updated: list[str] = []
    missing: list[str] = []
    for evidence_id in evidence_ids:
        row = store.update_resume_evidence(
            int(document["id"]), evidence_id, status="user_confirmed"
        )
        (updated if row else missing).append(evidence_id)
    return {
        "success": bool(updated),
        "updated": updated,
        "missing": missing,
        "document_id": document["id"],
    }


def correct_evidence(
    evidence_id: str,
    value: str,
    *,
    resume_id: int | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    root = _root(root)
    document, _resume = _load_resume(resume_id, root=root)
    if not value.strip():
        raise AppIntelError("INVALID_VALUE", "The corrected value must not be empty.")
    store = get_sqlite_store(root)
    row = store.update_resume_evidence(
        int(document["id"]), evidence_id, value=value.strip(), status="user_confirmed"
    )
    if row is None:
        raise AppIntelError("EVIDENCE_NOT_FOUND", "No evidence has that id.")
    return {"success": True, "evidence": row, "document_id": document["id"]}


# --------------------------------------------------------------------------------------
# Batches 4-7: fit, readiness, diagnostics, tailoring
# --------------------------------------------------------------------------------------


@dataclass
class Analysis:
    job: JobInput
    document: dict[str, Any]
    resume: ExtractedResume
    requirements: list[Requirement]
    report: MatchReport
    readiness: ReadinessReport
    diagnostics: DiagnosticReport
    semantic: dict[str, Any]


def _analyse(
    *,
    root: Path,
    job_url: str | None,
    job_description: str | None,
    resume_id: int | None,
    include_semantic: bool,
    today: date | None,
) -> Analysis:
    day = _today(today)
    job = _resolve_job(root, job_url=job_url, job_description=job_description)
    document, resume = _load_resume(resume_id, root=root)
    requirements = extract_requirements(job.text)[:MAX_REQUIREMENTS]
    hints: dict[str, str] = {}
    semantic: dict[str, Any] = {
        "available": False,
        "reason": "not requested",
    }
    if include_semantic and requirements and resume.evidence:
        text_hints, semantic = semantic_hints(
            [req.text for req in requirements],
            [ev.value for ev in resume.evidence],
            root=root,
        )
        hints = {
            req.req_id: text_hints[req.text]
            for req in requirements
            if req.text in text_hints
        }
    report = match_requirements(requirements, resume, today=day, semantic_hints=hints)
    readiness = build_readiness(report, resume)
    diagnostics = diagnose_resume(resume, today=day, match_report=report)
    return Analysis(
        job=job,
        document=document,
        resume=resume,
        requirements=requirements,
        report=report,
        readiness=readiness,
        diagnostics=diagnostics,
        semantic=semantic,
    )


def _target(analysis: Analysis) -> dict[str, Any]:
    return {
        "title": analysis.job.title,
        "company": analysis.job.company,
        "url": analysis.job.url,
        "source": analysis.job.source,
    }


def analyze_fit(
    *,
    job_url: str | None = None,
    job_description: str | None = None,
    resume_id: int | None = None,
    include_semantic: bool = False,
    root: Path | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    root = _root(root)
    analysis = _analyse(
        root=root,
        job_url=job_url,
        job_description=job_description,
        resume_id=resume_id,
        include_semantic=include_semantic,
        today=today,
    )
    return {
        "success": True,
        "target": _target(analysis),
        "resume": _resume_label(analysis.document),
        "requirements_count": len(analysis.requirements),
        "matching": analysis.report.to_dict(),
        "readiness": analysis.readiness.to_dict(),
        "diagnostics": analysis.diagnostics.to_dict(),
        "semantic": analysis.semantic,
        "limits": [
            "Missing resume information is unknown, not confirmed absence.",
            "Related technologies are never treated as equivalent.",
            "Readiness is not a hiring probability.",
        ],
    }


def diagnose_and_plan(
    *,
    job_url: str | None = None,
    job_description: str | None = None,
    resume_id: int | None = None,
    include_semantic: bool = False,
    root: Path | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    root = _root(root)
    analysis = _analyse(
        root=root,
        job_url=job_url,
        job_description=job_description,
        resume_id=resume_id,
        include_semantic=include_semantic,
        today=today,
    )
    plan = build_tailoring_plan(
        analysis.resume,
        analysis.report,
        target_title=analysis.job.title,
        target_company=analysis.job.company,
    )
    return {
        "success": True,
        "target": _target(analysis),
        "resume": _resume_label(analysis.document),
        "diagnostics": analysis.diagnostics.to_dict(),
        "tailoring_plan": plan.to_dict(),
        "readiness": analysis.readiness.to_dict(),
        "semantic": analysis.semantic,
    }


# --------------------------------------------------------------------------------------
# Batch 8: documents and bundle
# --------------------------------------------------------------------------------------


def _render_requirements(report: MatchReport) -> str:
    lines = [
        "# Requirement matching",
        "",
        "| Requirement | Kind | Mandatory | Status | Evidence |",
        "|---|---|---|---|---|",
    ]
    for match in report.matches[:MAX_REQUIREMENTS]:
        text = match.requirement.text.replace("|", "/")[:160]
        lines.append(
            f"| {text} | {match.requirement.kind} | "
            f"{match.requirement.mandatory} | {match.status} | "
            f"{', '.join(match.evidence_ids) or 'none'} |"
        )
    lines.append("")
    lines.append(
        "Unknown means no evidence was found; it never means the candidate lacks the "
        "qualification."
    )
    return "\n".join(lines) + "\n"


def _render_readiness(readiness: ReadinessReport) -> str:
    lines = [
        "# Application readiness checklist",
        "",
        f"- Hard eligibility: **{readiness.hard_eligibility}**",
        f"- Priority: **{readiness.priority}**",
        "",
        "## Components",
        "",
    ]
    for component in (
        readiness.mandatory,
        readiness.preferred,
        readiness.evidence_completeness,
    ):
        ratio = "n/a" if component.ratio is None else f"{component.ratio:.3f}"
        lines.append(
            f"- {component.name}: {component.numerator:g}/{component.denominator:g} "
            f"(ratio {ratio}). {component.explanation}"
        )
    lines.extend(["", "## Checklist", ""])
    for item in readiness.checklist:
        lines.append(f"- [{item.status}] {item.item}: {item.detail}")
    lines.extend(["", "## Unknown qualifications", ""])
    lines.extend(f"- {item}" for item in readiness.unknown_qualifications or ["None."])
    lines.extend(["", f"> {readiness.disclaimer}"])
    return "\n".join(lines) + "\n"


def _render_diagnostics(report: DiagnosticReport) -> str:
    lines = [
        "# Resume diagnostics",
        "",
        f"Observations: {report.observations}. Recommendations: {report.recommendations}.",
        "",
    ]
    for finding in report.findings:
        lines.append(
            f"- **{finding.severity}** ({finding.kind}) {finding.category}: "
            f"{finding.message}"
        )
    lines.extend(["", f"> {report.note}"])
    return "\n".join(lines) + "\n"


def _render_tailoring(plan: TailoringPlan) -> str:
    lines = [
        "# Tailoring plan",
        "",
        "Every statement below cites existing evidence. No fact was changed.",
        "",
        "## Reordered skills",
        "",
        ", ".join(plan.reordered_skills) or "None.",
        "",
        "## Suggested emphasis",
        "",
    ]
    for statement in plan.suggested_descriptions:
        lines.append(
            f"- {statement.text} (evidence: {', '.join(statement.evidence_ids)})"
        )
    lines.extend(["", "## Clarify with the candidate", ""])
    lines.extend(f"- {item}" for item in plan.clarification_items or ["None."])
    lines.extend(["", "## Comparison", ""])
    for key, value in plan.comparison.items():
        lines.append(f"- {key}: {value}")
    return "\n".join(lines) + "\n"


def _render_interview(kit: InterviewKit) -> str:
    lines = [
        "# Interview preparation",
        "",
        "## Technical topics",
        "",
    ]
    lines.extend(f"- {item['topic']}: {item['why']}" for item in kit.technical_topics)
    lines.extend(["", "## Practice questions", ""])
    lines.extend(f"- {item['question']}" for item in kit.practice_questions)
    lines.extend(["", "## Project discussion prompts", ""])
    lines.extend(f"- {item['prompt']}" for item in kit.project_prompts)
    lines.extend(["", "## Behavioural prompts", ""])
    lines.extend(f"- {item}" for item in kit.behavioural_prompts)
    lines.extend(["", "## STAR template", ""])
    lines.extend(f"- **{key}**: {value}" for key, value in kit.star_template.items())
    lines.extend(["", "## Gap and clarification questions", ""])
    lines.extend(f"- {item['question']}" for item in kit.gap_questions)
    lines.extend(f"- {item}" for item in kit.clarification_questions)
    lines.extend(["", f"> {kit.disclaimer}"])
    return "\n".join(lines) + "\n"


def _render_evidence(resume: ExtractedResume) -> str:
    lines = ["# Evidence references", ""]
    for ev in resume.evidence:
        lines.append(
            f"- `{ev.evidence_id}` {ev.kind} [{ev.status}] {ev.value[:160]} "
            f"({ev.source.label()})"
        )
    return "\n".join(lines) + "\n"


def _bundle_entries(
    analysis: Analysis,
    plan: TailoringPlan,
    letter: CoverLetterDraft,
    kit: InterviewKit,
) -> dict[str, str]:
    resume_text = analysis.resume.text[:MAX_BUNDLE_RESUME_CHARS]
    unresolved = list(
        dict.fromkeys(
            [
                *analysis.readiness.unknown_qualifications,
                *plan.clarification_items,
                *letter.placeholders,
            ]
        )
    )
    requirement_rows = [
        {
            "requirement": match.requirement.text,
            "kind": match.requirement.kind,
            "mandatory": match.requirement.mandatory,
            "status": match.status,
            "hard_violation": match.hard_violation,
            "evidence_ids": ",".join(match.evidence_ids),
            "explanation": match.explanation,
        }
        for match in analysis.report.matches[:MAX_REQUIREMENTS]
    ]
    evidence_index = [
        {
            "evidence_id": ev.evidence_id,
            "kind": ev.kind,
            "value": ev.value,
            "status": ev.status,
            "source": ev.source.label(),
        }
        for ev in analysis.resume.evidence
    ]
    readme = "\n".join(
        [
            "# Application bundle",
            "",
            (
                f"Target: {analysis.job.title or 'unknown role'} "
                f"at {analysis.job.company or 'unknown company'}"
            ),
            "",
            "Generated locally from candidate evidence. Nothing was submitted.",
            "",
            "Files:",
            "- resume-selected.md: the selected resume text (contact details redacted)",
            "- requirement-matching.md / .json / requirements.csv",
            "- readiness-checklist.md",
            "- resume-diagnostics.md",
            "- tailoring-plan.md",
            "- cover-letter.md",
            "- interview-preparation.md",
            "- evidence-references.json / .md",
            "- unresolved-questions.md",
            "",
            (
                "Limits: readiness is not a hiring probability; ATS diagnostics are not a "
                "vendor score; outcomes are not predicted."
            ),
        ]
    )
    return {
        "README.md": readme + "\n",
        "resume-selected.md": resume_text,
        "requirement-matching.md": _render_requirements(analysis.report),
        "requirement-matching.json": json.dumps(
            analysis.report.to_dict(), indent=2, default=str
        ),
        "requirements.csv": csv_text(
            requirement_rows,
            [
                "requirement",
                "kind",
                "mandatory",
                "status",
                "hard_violation",
                "evidence_ids",
                "explanation",
            ],
        ),
        "readiness-checklist.md": _render_readiness(analysis.readiness),
        "readiness.json": json.dumps(
            analysis.readiness.to_dict(), indent=2, default=str
        ),
        "resume-diagnostics.md": _render_diagnostics(analysis.diagnostics),
        "tailoring-plan.md": _render_tailoring(plan),
        "tailoring-plan.json": json.dumps(plan.to_dict(), indent=2, default=str),
        "cover-letter.md": letter.body,
        "cover-letter-context.json": json.dumps(
            letter.writing_context, indent=2, default=str
        ),
        "interview-preparation.md": _render_interview(kit),
        "interview-preparation.json": json.dumps(kit.to_dict(), indent=2, default=str),
        "evidence-references.md": _render_evidence(analysis.resume),
        "evidence-references.json": json.dumps(evidence_index, indent=2),
        "unresolved-questions.md": "# Unresolved questions\n\n"
        + ("\n".join(f"- {item}" for item in unresolved) or "- None.")
        + "\n",
    }


def prepare_documents(
    *,
    job_url: str | None = None,
    job_description: str | None = None,
    resume_id: int | None = None,
    motivation: str | None = None,
    candidate_name: str | None = None,
    output_dir: str | None = None,
    overwrite: bool = False,
    include_semantic: bool = False,
    root: Path | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    root = _root(root)
    analysis = _analyse(
        root=root,
        job_url=job_url,
        job_description=job_description,
        resume_id=resume_id,
        include_semantic=include_semantic,
        today=today,
    )
    plan = build_tailoring_plan(
        analysis.resume,
        analysis.report,
        target_title=analysis.job.title,
        target_company=analysis.job.company,
    )
    letter = build_cover_letter(
        analysis.resume,
        analysis.report,
        target_title=analysis.job.title,
        target_company=analysis.job.company,
        motivation=motivation,
        candidate_name=candidate_name,
    )
    kit = build_interview_kit(analysis.resume, analysis.report)
    result: dict[str, Any] = {
        "success": True,
        "target": _target(analysis),
        "resume": _resume_label(analysis.document),
        "cover_letter": letter.to_dict(),
        "readiness_priority": analysis.readiness.priority,
        "explicit_missing_documents": analysis.readiness.missing_documents,
    }
    if output_dir:
        entries = _bundle_entries(analysis, plan, letter, kit)
        try:
            exported = export_bundle(output_dir, entries, overwrite=overwrite)
        except BundleError as exc:
            raise AppIntelError(exc.code, exc.message) from exc
        store = get_sqlite_store(root)
        store.save_application_preparation(
            job_url=analysis.job.url or "inline",
            document_id=int(analysis.document["id"]),
            kind="bundle",
            payload={
                "files": exported.files,
                "zip_path": exported.zip_path,
                "total_bytes": exported.total_bytes,
                "hard_eligibility": analysis.readiness.hard_eligibility,
                "priority": analysis.readiness.priority,
            },
        )
        result["bundle"] = exported.to_dict()
    else:
        result["bundle"] = None
        result["bundle_hint"] = (
            "Pass output_dir to export the full bundle safely; drafts are returned "
            "inline otherwise."
        )
    return result


def prepare_interview(
    *,
    job_url: str | None = None,
    job_description: str | None = None,
    resume_id: int | None = None,
    include_semantic: bool = False,
    root: Path | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    root = _root(root)
    analysis = _analyse(
        root=root,
        job_url=job_url,
        job_description=job_description,
        resume_id=resume_id,
        include_semantic=include_semantic,
        today=today,
    )
    kit = build_interview_kit(analysis.resume, analysis.report)
    return {
        "success": True,
        "target": _target(analysis),
        "resume": _resume_label(analysis.document),
        "interview_kit": kit.to_dict(),
        "semantic": analysis.semantic,
    }


# --------------------------------------------------------------------------------------
# Batch 10: outcomes
# --------------------------------------------------------------------------------------


def analyze_outcomes(
    *,
    period_days: int | None = None,
    root: Path | None = None,
    now: Any = None,
) -> dict[str, Any]:
    root = _root(root)
    applications = list_applications(root=root)
    events = list_all_application_events(root=root)
    analytics: OutcomeAnalytics = compute_outcomes(
        applications, events, now=now, period_days=period_days
    )
    return {
        "success": True,
        "tracked_applications": len(applications),
        **analytics.to_dict(),
    }
