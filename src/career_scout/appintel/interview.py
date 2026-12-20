"""Deterministic interview preparation from requirements and candidate evidence.

Generated practice questions are generic prompts derived from a skill or an
evidence record. They are not actual company interview questions, and the kit
never fabricates candidate answers, experiences or a company hiring process.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from career_scout.appintel.matching import MatchReport
from career_scout.appintel.models import ExtractedResume

DISCLAIMER = (
    "These are practice prompts generated from the job text and your evidence. "
    "They are not actual company interview questions and do not describe any "
    "company's process."
)

_BEHAVIOURAL = [
    "Describe a project where requirements were ambiguous. How did you clarify them?",
    "Describe a production incident you handled. What was your role and the outcome?",
    "Describe a disagreement with a teammate. How was it resolved?",
    "Describe something you built that you would design differently now.",
    "Describe how you prioritise when two deadlines collide.",
]


@dataclass
class InterviewKit:
    technical_topics: list[dict[str, object]]
    practice_questions: list[dict[str, object]]
    project_prompts: list[dict[str, object]]
    behavioural_prompts: list[str]
    star_template: dict[str, str]
    gap_questions: list[dict[str, object]]
    clarification_questions: list[str]
    priorities: list[str]
    market_context: list[str] = field(default_factory=list)
    disclaimer: str = DISCLAIMER

    def to_dict(self) -> dict[str, object]:
        return {
            "technical_topics": list(self.technical_topics),
            "practice_questions": list(self.practice_questions),
            "project_prompts": list(self.project_prompts),
            "behavioural_prompts": list(self.behavioural_prompts),
            "star_template": dict(self.star_template),
            "gap_questions": list(self.gap_questions),
            "clarification_questions": list(self.clarification_questions),
            "priorities": list(self.priorities),
            "market_context": list(self.market_context),
            "disclaimer": self.disclaimer,
        }


def _star_template() -> dict[str, str]:
    return {
        "Situation": "Where and when it happened, in one or two sentences. [fill in]",
        "Task": "What you were responsible for. [fill in]",
        "Action": "What you did, in order, and why. [fill in]",
        "Result": "The measured outcome, only if you can support the number. [fill in]",
        "guidance": (
            "Use one real example per answer. Do not reuse a metric you cannot "
            "support from your resume."
        ),
    }


def build_interview_kit(
    resume: ExtractedResume,
    match_report: MatchReport,
    *,
    skill_demand: dict[str, float] | None = None,
) -> InterviewKit:
    demand = skill_demand or {}
    technical: list[dict[str, object]] = []
    questions: list[dict[str, object]] = []
    gaps: list[dict[str, object]] = []
    priorities: list[str] = []

    for match in match_report.matches:
        skills = [skill for group in match.requirement.skills for skill in group]
        if not skills:
            continue
        if match.status == "explicitly_incompatible":
            priorities.insert(
                0, f"Resolve hard conflict: {match.requirement.text[:100]}"
            )
            continue
        if match.status == "unknown" and match.counts_toward_mandatory:
            for skill in skills:
                gaps.append(
                    {
                        "skill": skill,
                        "question": (
                            f"Can you describe any experience with {skill}? The resume "
                            "does not evidence it, which is unknown rather than missing."
                        ),
                        "evidence_ids": [],
                    }
                )
                priorities.insert(0, f"Clarify {skill} (mandatory, unevidenced)")
            continue
        if match.status not in {"matched", "partially_matched"}:
            continue
        for skill in skills:
            if any(t["topic"] == skill for t in technical):
                continue
            technical.append(
                {
                    "topic": skill,
                    "why": "Named in the job requirements and evidenced in the resume.",
                    "evidence_ids": list(match.evidence_ids),
                    "market_demand": demand.get(skill),
                }
            )
            questions.append(
                {
                    "question": f"Explain a design decision you made using {skill}.",
                    "topic": skill,
                    "basis": "requirement+evidence",
                    "company_specific": False,
                }
            )
            questions.append(
                {
                    "question": (
                        f"Describe a production problem involving {skill}: symptoms, "
                        "diagnosis, fix and how you verified it."
                    ),
                    "topic": skill,
                    "basis": "requirement+evidence",
                    "company_specific": False,
                }
            )
            priorities.append(f"Practice {skill}")

    project_prompts: list[dict[str, object]] = []
    for ev in resume.evidence:
        if ev.kind != "project" or not ev.is_strong:
            continue
        project_prompts.append(
            {
                "evidence_id": ev.evidence_id,
                "prompt": f"Walk me through {ev.value[:160]!r}: goal, your role, trade-offs and result.",
                "source": ev.source.label(),
            }
        )
        if len(project_prompts) >= 8:
            break

    for ev in resume.evidence:
        if ev.kind == "achievement" and ev.is_strong:
            project_prompts.append(
                {
                    "evidence_id": ev.evidence_id,
                    "prompt": f"What did you personally do to achieve: {ev.value[:160]}?",
                    "source": ev.source.label(),
                }
            )
            break

    clarification: list[str] = []
    for match in match_report.matches:
        if match.status in {"unknown", "partially_matched"}:
            clarification.append(
                f"What is your actual experience with: {match.requirement.text[:140]}?"
            )
    for ev in resume.evidence:
        if ev.status == "ambiguous":
            clarification.append(
                f"Can you confirm the ambiguous entry at {ev.source.label()}?"
            )

    if demand:
        technical.sort(key=lambda item: -(item.get("market_demand") or 0.0))
    return InterviewKit(
        technical_topics=technical[:15],
        practice_questions=questions[:24],
        project_prompts=project_prompts,
        behavioural_prompts=list(_BEHAVIOURAL),
        star_template=_star_template(),
        gap_questions=gaps[:12],
        clarification_questions=list(dict.fromkeys(clarification))[:16],
        priorities=list(dict.fromkeys(priorities))[:12],
        market_context=[
            f"{skill}: local demand signal {score:g}"
            for skill, score in sorted(demand.items(), key=lambda kv: -kv[1])[:5]
            if score
        ],
    )
