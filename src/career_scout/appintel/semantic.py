"""Optional semantic hints for application matching.

Reuses the v0.7.0 local BGE ONNX backend, only when explicitly enabled. It runs
offline on this machine, never downloads a model, never persists candidate
embeddings, and never changes a requirement status. A hint can suggest related
experience; it cannot establish a qualification.
"""

from __future__ import annotations

import math
from pathlib import Path

MAX_TEXTS = 32
MAX_TEXT_CHARS = 512
DEFAULT_THRESHOLD = 0.55


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if not norm_a or not norm_b:
        return 0.0
    return dot / (norm_a * norm_b)


def _embed_all(backend, texts: list[str], batch_size: int, *, query: bool) -> list:
    vectors: list = []
    for start in range(0, len(texts), batch_size):
        vectors.extend(backend.embed(texts[start : start + batch_size], query=query))
    return vectors


def semantic_hints(
    requirement_texts: list[str],
    evidence_texts: list[str],
    *,
    root: Path,
    threshold: float = DEFAULT_THRESHOLD,
) -> tuple[dict[str, str], dict[str, object]]:
    """Return ``(hints, status)``; hints map a requirement text to a soft note.

    ``hints`` is empty and ``status.available`` is false whenever the optional
    backend is disabled, missing or fails. Callers keep their deterministic
    result either way.
    """
    status: dict[str, object] = {
        "available": False,
        "reason": "disabled",
        "model_downloads": False,
        "persisted_candidate_embeddings": False,
        "remote_inference": False,
    }
    if not requirement_texts or not evidence_texts:
        status["reason"] = "nothing_to_compare"
        return {}, status
    try:
        from career_scout.semantic_backend import (
            SemanticConfig,
            SemanticError,
            get_backend,
        )

        config = SemanticConfig.from_environment(root)
        if not config.enabled:
            status["reason"] = "set CAREER_SCOUT_SEMANTIC=1 to enable"
            return {}, status
        backend = get_backend(config)
        reqs = [text[:MAX_TEXT_CHARS] for text in requirement_texts[:MAX_TEXTS]]
        evs = [text[:MAX_TEXT_CHARS] for text in evidence_texts[:MAX_TEXTS]]
        req_vectors = _embed_all(backend, reqs, config.batch_size, query=True)
        ev_vectors = _embed_all(backend, evs, config.batch_size, query=False)
        hints: dict[str, str] = {}
        for idx, req in enumerate(reqs):
            best_score = 0.0
            best_text = ""
            for jdx, ev in enumerate(evs):
                score = _cosine(
                    [float(x) for x in req_vectors[idx]],
                    [float(x) for x in ev_vectors[jdx]],
                )
                if score > best_score:
                    best_score, best_text = score, ev
            if best_score >= threshold and best_text:
                hints[req] = (
                    f"Semantic similarity {best_score:.2f} to evidence "
                    f"{best_text[:120]!r}; this is a hint, not a qualification."
                )
        status.update(
            {
                "available": True,
                "reason": "ok",
                "compared": {"requirements": len(reqs), "evidence": len(evs)},
                "threshold": threshold,
            }
        )
        return hints, status
    except SemanticError as exc:
        status["reason"] = str(exc.as_dict().get("code", "semantic_error"))
        return {}, status
    except Exception as exc:  # noqa: BLE001 - optional native stack
        status["reason"] = f"unavailable ({type(exc).__name__})"
        return {}, status


def apply_hints_to_matches(
    matches: list[dict[str, object]], hints: dict[str, str]
) -> None:
    """Attach hints to already-serialised matches; never touch status or hard flags."""
    for match in matches:
        text = str(match.get("text", ""))
        hint = hints.get(text)
        if hint:
            match["semantic_hint"] = hint
