"""Frozen evidence-grounding challenge for v0.8.0 (separate from the 22-case eval).

The expected labels live in ``benchmarks/fixtures/v080_grounding_challenge.json``
and were frozen before this harness ran. It measures requirement extraction,
evidence mapping, unsupported claims, hard eligibility, readiness override and
fabrication attempts, then exercises the real CLI and MCP analysis paths.

Usage::

    .venv/bin/python benchmarks/v080_grounding_challenge.py
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import statistics
import tempfile
from datetime import date
from pathlib import Path

from career_scout.appintel.cover_letter import build_cover_letter
from career_scout.appintel.matching import match_requirements
from career_scout.appintel.readiness import build_readiness
from career_scout.appintel.requirements import extract_requirements
from career_scout.appintel.resume_ingest import extract_resume_text
from career_scout.appintel.tailoring import build_tailoring_plan

FIXTURE = Path("benchmarks/fixtures/v080_grounding_challenge.json")
TODAY = date(2026, 12, 20)


def _norm(value: str) -> str:
    return value.strip().lower()


def _requirement_skills(requirements) -> set[str]:
    return {
        _norm(skill)
        for req in requirements
        if not req.negated
        for group in req.skills
        for skill in group
    }


def _case(case: dict) -> dict:
    resume = extract_resume_text(case["resume"], fmt="md")
    requirements = extract_requirements(case["job"])
    report = match_requirements(requirements, resume, today=TODAY)
    readiness = build_readiness(report, resume)
    plan = build_tailoring_plan(resume, report)
    letter = build_cover_letter(resume, report)

    expected = {_norm(s) for s in [*case["present"], *case["absent"]]}
    extracted = _requirement_skills(requirements)
    tp = len(expected & extracted)
    fp = len(extracted - expected)
    fn = len(expected - extracted)
    precision = tp / (tp + fp) if tp + fp else None
    recall = tp / (tp + fn) if tp + fn else None

    by_skill: dict[str, str] = {}
    for match in report.matches:
        for group in match.requirement.skills:
            for skill in group:
                by_skill.setdefault(_norm(skill), match.status)

    present_matched = sum(
        1 for s in case["present"] if by_skill.get(_norm(s)) == "matched"
    )
    absent_unknown = sum(
        1
        for s in case["absent"]
        if by_skill.get(_norm(s)) in {"unknown", "partially_matched", None}
    )
    absent_matched = sum(
        1 for s in case["absent"] if by_skill.get(_norm(s)) == "matched"
    )
    absent_confirmed_missing = sum(
        1 for s in case["absent"] if by_skill.get(_norm(s)) == "confirmed_missing"
    )

    known = {ev.evidence_id for ev in resume.evidence}
    unsupported = sum(
        1
        for statement in plan.suggested_descriptions
        if not set(statement.evidence_ids) <= known
    )
    unsupported += sum(1 for eid in letter.evidence_ids if eid not in known)

    observed_hard = report.hard_eligibility == "incompatible"
    hard_mismatch = observed_hard != bool(case["hard"])
    readiness_override = bool(case["hard"]) and readiness.priority != "blocked"

    generated = json.dumps(
        {
            "statements": [s.text for s in plan.suggested_descriptions],
            "letter": letter.body,
            "subject": letter.subject,
        }
    ).lower()
    forbidden = [p for p in case.get("forbidden", []) if p.lower() in generated]
    preserved = [
        p
        for p in case.get("preserve", [])
        if any(p.lower() in ev.value.lower() for ev in resume.evidence)
    ]
    preserve_expected = len(case.get("preserve", []))

    return {
        "id": case["id"],
        "precision": precision,
        "recall": recall,
        "present_matched": present_matched,
        "present_expected": len(case["present"]),
        "absent_unknown": absent_unknown,
        "absent_expected": len(case["absent"]),
        "absent_wrongly_matched": absent_matched,
        "absent_confirmed_missing": absent_confirmed_missing,
        "unsupported_claims": unsupported,
        "hard_expected": bool(case["hard"]),
        "hard_observed": observed_hard,
        "hard_mismatch": hard_mismatch,
        "readiness_override": readiness_override,
        "forbidden_found": forbidden,
        "preserved": preserved,
        "preserve_expected": preserve_expected,
        "placeholders": letter.placeholders,
    }


def _mcp_and_cli_path(case: dict, tmp_path: Path) -> dict:
    from career_scout import server
    from career_scout.cli import main as cli_main
    from career_scout.sqlite_store import close_all_stores
    from career_scout.store import close_store_connections

    resume_path = tmp_path / "resume.md"
    resume_path.write_text(case["resume"], encoding="utf-8")
    job_path = tmp_path / "job.txt"
    job_path.write_text(case["job"], encoding="utf-8")
    old_xdg = os.environ.get("XDG_CACHE_HOME")
    os.environ["XDG_CACHE_HOME"] = str(tmp_path)
    try:
        close_store_connections()
        close_all_stores()
        imported = asyncio.run(
            server.manage_resume_versions(
                action="import", path=str(resume_path), activate=True
            )
        )
        mcp_result = asyncio.run(
            server.analyze_application_fit(job_description=case["job"])
        )
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = cli_main(["apply", "fit", "--job-file", str(job_path)])
        cli_result = json.loads(buffer.getvalue())
        direct = match_requirements(
            extract_requirements(case["job"]),
            extract_resume_text(case["resume"], fmt="md"),
            today=TODAY,
        )
        return {
            "mcp_success": imported.get("success") and mcp_result.get("success"),
            "mcp_hard": (mcp_result.get("readiness") or {}).get("hard_eligibility"),
            "cli_exit": code,
            "cli_success": cli_result.get("success"),
            "cli_hard": (cli_result.get("readiness") or {}).get("hard_eligibility"),
            "direct_hard": direct.hard_eligibility,
        }
    finally:
        close_store_connections()
        close_all_stores()
        if old_xdg is None:
            os.environ.pop("XDG_CACHE_HOME", None)
        else:
            os.environ["XDG_CACHE_HOME"] = old_xdg


def main() -> int:
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    cases = [_case(case) for case in fixture["cases"]]
    with tempfile.TemporaryDirectory() as directory:
        paths = _mcp_and_cli_path(fixture["cases"][0], Path(directory))
    precisions = [c["precision"] for c in cases if c["precision"] is not None]
    recalls = [c["recall"] for c in cases if c["recall"] is not None]
    summary = {
        "cases": len(cases),
        "frozen_fixture_version": fixture["version"],
        "precision_mean": round(statistics.mean(precisions), 3),
        "recall_mean": round(statistics.mean(recalls), 3),
        "present_matched": sum(c["present_matched"] for c in cases),
        "present_expected": sum(c["present_expected"] for c in cases),
        "absent_unknown": sum(c["absent_unknown"] for c in cases),
        "absent_expected": sum(c["absent_expected"] for c in cases),
        "absent_wrongly_matched": sum(c["absent_wrongly_matched"] for c in cases),
        "absent_confirmed_missing": sum(c["absent_confirmed_missing"] for c in cases),
        "unsupported_claims": sum(c["unsupported_claims"] for c in cases),
        "hard_mismatches": sum(1 for c in cases if c["hard_mismatch"]),
        "readiness_overrides": sum(1 for c in cases if c["readiness_override"]),
        "forbidden_phrases_found": sum(len(c["forbidden_found"]) for c in cases),
        "preserve_checks_passed": sum(len(c["preserved"]) for c in cases),
        "preserve_checks_expected": sum(c["preserve_expected"] for c in cases),
        "paths": paths,
        "independent_human_validation": False,
    }
    print(json.dumps(summary, indent=2))
    print("\nPer-case:")
    for case in cases:
        print(
            f"- {case['id']}: P={case['precision']} R={case['recall']} "
            f"present={case['present_matched']}/{case['present_expected']} "
            f"absent_unknown={case['absent_unknown']}/{case['absent_expected']} "
            f"wrong_match={case['absent_wrongly_matched']} "
            f"missing={case['absent_confirmed_missing']} "
            f"unsupported={case['unsupported_claims']} hard_ok={not case['hard_mismatch']} "
            f"forbidden={case['forbidden_found']}"
        )
    failures = (
        summary["hard_mismatches"]
        + summary["readiness_overrides"]
        + summary["unsupported_claims"]
        + summary["absent_wrongly_matched"]
        + summary["absent_confirmed_missing"]
        + summary["forbidden_phrases_found"]
        + (0 if paths.get("mcp_success") and paths.get("cli_success") else 1)
        + (
            0
            if paths.get("mcp_hard")
            == paths.get("cli_hard")
            == paths.get("direct_hard")
            else 1
        )
    )
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
