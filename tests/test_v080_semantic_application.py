"""v0.8.0 actual-model semantic application matching (opt-in, offline).

Run with the semantic extra and prepared pinned artifacts::

    CAREER_SCOUT_TEST_MODEL_DIR=<revision dir> CAREER_SCOUT_SEMANTIC=1 \
      python -m pytest tests/test_v080_semantic_application.py -m actual_model
"""

from __future__ import annotations

import os
import shutil
import socket
import time
from datetime import date
from pathlib import Path

import pytest

from career_scout.appintel.matching import match_requirements
from career_scout.appintel.requirements import extract_requirements
from career_scout.appintel.resume_ingest import extract_resume_text
from career_scout.appintel.semantic import semantic_hints
from career_scout.semantic_backend import REVISION

pytestmark = pytest.mark.actual_model


def _model_root(tmp_path: Path) -> Path:
    directory = os.getenv("CAREER_SCOUT_TEST_MODEL_DIR")
    if not directory:
        pytest.skip("Set CAREER_SCOUT_TEST_MODEL_DIR to prepared model artifacts")
    root = tmp_path / "cache"
    target = root / "models" / REVISION
    target.mkdir(parents=True)
    for name in ("model_quantized.onnx", "tokenizer.json"):
        shutil.copy2(Path(directory) / name, target / name)
    return root


@pytest.fixture
def offline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = _model_root(tmp_path)
    monkeypatch.setenv("CAREER_SCOUT_SEMANTIC", "1")

    def no_network(*args, **kwargs):
        raise AssertionError("offline inference attempted a network connection")

    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    return root


def test_semantic_hints_are_soft_and_leave_no_candidate_artifacts(
    offline: Path,
) -> None:
    before = sorted(path for path in offline.rglob("*") if "models" not in path.parts)
    requirement_texts = [
        "Kubernetes required",
        "Graphic design required",
        "Container orchestration experience",
    ]
    evidence_texts = [
        "Managed Kubernetes clusters in production",
        "Built a Docker Compose stack",
        "Python backend services",
    ]
    hints, status = semantic_hints(requirement_texts, evidence_texts, root=offline)
    assert status["available"] is True
    assert status["remote_inference"] is False
    assert status["model_downloads"] is False
    assert status["persisted_candidate_embeddings"] is False
    assert status["compared"] == {"requirements": 3, "evidence": 3}
    for hint in hints.values():
        assert "hint, not a qualification" in hint
    after = sorted(path for path in offline.rglob("*") if "models" not in path.parts)
    assert after == before


def test_semantic_hints_never_change_status_or_hard_eligibility(
    offline: Path,
) -> None:
    resume = extract_resume_text(
        "## Skills\nPython, Docker\n## Contact\nPune, India\n"
        "## Experience\nEngineer at X (Jan 2020 - Present)\n",
        fmt="md",
    )
    requirements = extract_requirements(
        "Requirements:\n- Kubernetes required\n- Must be located in United States"
    )
    today = date(2026, 12, 20)
    baseline = match_requirements(requirements, resume, today=today)
    _hints, status = semantic_hints(
        [req.text for req in requirements],
        [ev.value for ev in resume.evidence],
        root=offline,
    )
    assert status["available"] is True
    forced = {
        req.req_id: "Semantic similarity to Docker experience; hint only."
        for req in requirements
    }
    with_hints = match_requirements(
        requirements, resume, today=today, semantic_hints=forced
    )
    assert [m.status for m in baseline.matches] == [
        m.status for m in with_hints.matches
    ]
    assert baseline.hard_eligibility == with_hints.hard_eligibility
    assert all(
        m.hard_violation == b.hard_violation
        for m, b in zip(with_hints.matches, baseline.matches, strict=True)
    )
    unknown_skill = [
        m
        for m in with_hints.matches
        if m.requirement.kind == "skill" and m.status == "unknown"
    ]
    assert unknown_skill and unknown_skill[0].semantic_hint


def test_semantic_inputs_are_bounded_and_warm_latency_is_bounded(
    offline: Path,
) -> None:
    requirement_texts = [f"Skill {index} required" for index in range(40)]
    evidence_texts = [f"Evidence {index}" for index in range(40)]
    semantic_hints(requirement_texts[:2], evidence_texts[:2], root=offline)
    started = time.perf_counter()
    _hints, status = semantic_hints(requirement_texts, evidence_texts, root=offline)
    elapsed_ms = (time.perf_counter() - started) * 1000
    assert status["available"] is True
    assert status["compared"] == {"requirements": 32, "evidence": 32}
    assert elapsed_ms < 2000, f"warm semantic matching took {elapsed_ms:.0f} ms"


def test_semantic_fallback_when_disabled(
    offline: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CAREER_SCOUT_SEMANTIC", raising=False)
    hints, status = semantic_hints(
        ["Kubernetes required"], ["Docker experience"], root=offline
    )
    assert hints == {}
    assert status["available"] is False
    assert "CAREER_SCOUT_SEMANTIC" in status["reason"]
