"""Evidence-based resume tailoring plans.

The plan selects, reorders and highlights existing evidence. It never rewrites a
fact: employers, dates, titles, qualifications and metrics stay exactly as read
unless the candidate explicitly confirms a correction. No metric, year of
experience, certification or technology is generated.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from career_scout.appintel.matching import MatchReport
from career_scout.appintel.models import Evidence, ExtractedResume


@dataclass
class PlanStatement:
    text: str
    evidence_ids: list[str]
    kind: str  # suggestion | highlight | clarification
    supported: bool = True

    def to_dict(self) -> dict[str, object]:
        return {
            "text": self.text,
            "evidence_ids": list(self.evidence_ids),
            "kind": self.kind,
            "supported": self.supported,
        }


@dataclass
class TailoringPlan:
    target_title: str
    target_company: str
    selected_experience: list[dict[str, object]]
    prioritized_projects: list[dict[str, object]]
    reordered_skills: list[str]
    highlighted_achievements: list[dict[str, object]]
    suggested_descriptions: list[PlanStatement]
    requirement_mapping: list[dict[str, object]]
    clarification_items: list[str]
    comparison: dict[str, object]
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {
            "target_title": self.target_title,
            "target_company": self.target_company,
            "selected_experience": list(self.selected_experience),
            "prioritized_projects": list(self.prioritized_projects),
            "reordered_skills": list(self.reordered_skills),
            "highlighted_achievements": list(self.highlighted_achievements),
            "suggested_descriptions": [
                s.to_dict() for s in self.suggested_descriptions
            ],
            "requirement_mapping": list(self.requirement_mapping),
            "clarification_items": list(self.clarification_items),
            "comparison": dict(self.comparison),
            "notes": list(self.notes),
        }


def _requirement_skill_names(match_report: MatchReport) -> list[str]:
    out: list[str] = []
    for match in match_report.matches:
        for group in match.requirement.skills:
            for skill in group:
                if skill not in out:
                    out.append(skill)
    return out


def _score_evidence(ev: Evidence, wanted: list[str]) -> int:
    haystack = f"{ev.value} {ev.excerpt}".lower()
    return sum(1 for skill in wanted if skill.lower() in haystack)


def _rank_items(
    resume: ExtractedResume, kind: str, wanted: list[str], limit: int
) -> list[tuple[Evidence, int]]:
    items = [
        (ev, _score_evidence(ev, wanted))
        for ev in resume.evidence
        if ev.kind == kind and ev.is_strong
    ]
    items.sort(key=lambda pair: (-pair[1], pair[0].source.line_start))
    return items[:limit]


def build_tailoring_plan(
    resume: ExtractedResume,
    match_report: MatchReport,
    *,
    target_title: str = "",
    target_company: str = "",
) -> TailoringPlan:
    all_skills = [ev.value for ev in resume.evidence if ev.kind == "skill"]
    requirement_skills = _requirement_skill_names(match_report)
    wanted = [
        s for s in requirement_skills if any(s.lower() == a.lower() for a in all_skills)
    ]
    experience = _rank_items(resume, "experience", wanted, 8)
    projects = _rank_items(resume, "project", wanted, 6)
    achievements = _rank_items(resume, "achievement", wanted, 8)

    matched = wanted
    reordered = list(dict.fromkeys([*matched, *all_skills]))

    statements: list[PlanStatement] = []
    for ev, score in experience:
        meta = ev.metadata
        title = str(meta.get("title") or "")
        employer = str(meta.get("employer") or "")
        start = meta.get("start")
        end = meta.get("end")
        dates = ""
        if isinstance(start, dict) and start.get("year"):
            dates = str(start.get("year"))
            if isinstance(end, dict) and end.get("year"):
                dates += f"-{end.get('year')}"
            elif meta.get("is_current"):
                dates += "-present"
        label = " at ".join(part for part in (title, employer) if part) or "this role"
        if score:
            statements.append(
                PlanStatement(
                    text=(
                        f"Lead with {label}{f' ({dates})' if dates else ''}: it already "
                        f"evidences {', '.join(s for s in wanted if s.lower() in ev.value.lower())}."
                    ),
                    evidence_ids=[ev.evidence_id],
                    kind="suggestion",
                )
            )
        else:
            statements.append(
                PlanStatement(
                    text=(
                        f"Keep {label} but make its scope concrete using only facts "
                        "already present; no dates or metrics were changed."
                    ),
                    evidence_ids=[ev.evidence_id],
                    kind="suggestion",
                )
            )

    for ev, _score in projects:
        statements.append(
            PlanStatement(
                text=(
                    f"Prioritise the project described as {ev.value[:120]!r}; it is "
                    "already in the document and can be moved up."
                ),
                evidence_ids=[ev.evidence_id],
                kind="suggestion",
            )
        )

    for ev, _score in achievements:
        statements.append(
            PlanStatement(
                text=f"Highlight this existing achievement: {ev.value[:160]}",
                evidence_ids=[ev.evidence_id],
                kind="highlight",
            )
        )

    mapping: list[dict[str, object]] = []
    for match in match_report.matches:
        mapping.append(
            {
                "requirement": match.requirement.text[:200],
                "kind": match.requirement.kind,
                "mandatory": match.requirement.mandatory,
                "status": match.status,
                "evidence_ids": list(match.evidence_ids),
                "explanation": match.explanation,
            }
        )

    clarification: list[str] = []
    for match in match_report.matches:
        if (
            match.status in {"unknown", "partially_matched"}
            and match.counts_toward_mandatory
        ):
            clarification.append(
                f"Clarify {match.requirement.kind}: {match.requirement.text[:160]}"
            )
    for ev in resume.evidence:
        if ev.status == "ambiguous":
            clarification.append(
                f"Confirm the ambiguous entry at {ev.source.label()}: {ev.value[:120]}"
            )

    original_skills = len(all_skills)
    comparison = {
        "original_skills": original_skills,
        "matched_skills": len(matched),
        "matched_skill_ratio": (
            round(len(matched) / original_skills, 3) if original_skills else None
        ),
        "projected_matched_skills": len(matched),
        "projected_note": (
            "Reordering and emphasis do not change factual coverage. Coverage only "
            "changes when the candidate supplies and confirms new evidence."
        ),
        "facts_changed": 0,
    }

    return TailoringPlan(
        target_title=target_title,
        target_company=target_company,
        selected_experience=[
            {
                "evidence_id": ev.evidence_id,
                "value": ev.value,
                "source": ev.source.label(),
                "relevance": score,
            }
            for ev, score in experience
        ],
        prioritized_projects=[
            {
                "evidence_id": ev.evidence_id,
                "value": ev.value,
                "source": ev.source.label(),
                "relevance": score,
            }
            for ev, score in projects
        ],
        reordered_skills=reordered,
        highlighted_achievements=[
            {
                "evidence_id": ev.evidence_id,
                "value": ev.value,
                "source": ev.source.label(),
            }
            for ev, _score in achievements
        ],
        suggested_descriptions=statements,
        requirement_mapping=mapping,
        clarification_items=list(dict.fromkeys(clarification)),
        comparison=comparison,
        notes=[
            "Every statement cites an evidence ID; nothing was invented.",
            "The original resume is never modified or replaced.",
            "Client-generated text is an unverified draft until the user reviews it.",
        ],
    )
