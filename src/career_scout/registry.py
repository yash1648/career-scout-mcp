"""Curated, provenance-validated ATS company registry loader."""

from __future__ import annotations

import json
from importlib import resources
from typing import Any

from career_scout.adapters.ats_boards import (
    _SUPPORTED_PROVIDERS,
    build_board_url,
    validate_board_token,
)
from career_scout.sqlite_store import SqliteStore


def load_curated_registry_entries() -> list[dict[str, Any]]:
    """Load validated curated ATS entries packaged in ``career_scout.data``."""
    try:
        data_file = resources.files("career_scout.data").joinpath(
            "curated_ats_registry.json"
        )
        raw = json.loads(data_file.read_text(encoding="utf-8"))
    except (FileNotFoundError, ModuleNotFoundError, OSError, json.JSONDecodeError):
        return []
    if not isinstance(raw, list):
        return []

    validated: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        provider = str(item.get("provider") or "").strip().lower()
        token = str(item.get("board_token") or "").strip()
        company = str(item.get("company_name") or "").strip()
        if not company or provider not in _SUPPORTED_PROVIDERS:
            continue
        try:
            safe_token = validate_board_token(token)
            board_url = build_board_url(provider, safe_token)  # type: ignore[arg-type]
        except ValueError:
            continue
        key = (provider, safe_token)
        if key in seen:
            continue
        seen.add(key)
        validated.append(
            {
                "company_name": company,
                "company_website": item.get("company_website"),
                "provider": provider,
                "board_token": safe_token,
                "board_url": board_url,
                "discovery_provenance": str(
                    item.get("discovery_provenance") or "curated_verified"
                ),
                "categories": list(item.get("categories") or []),
                "india_jobs_count": int(item.get("india_jobs_count") or 0),
                "intern_jobs_count": int(item.get("intern_jobs_count") or 0),
                "health_status": str(item.get("health_status") or "ok"),
                "last_verified_at": item.get("last_verified_at"),
            }
        )
    return validated


def sync_curated_registry_to_store(
    store: SqliteStore, *, enable_seeded: bool = False
) -> int:
    """Idempotently seed curated registry entries into SQLite without enabling them by default."""
    entries = load_curated_registry_entries()
    if not entries:
        return 0
    return store.seed_curated_ats_registry(entries, enable_seeded=enable_seeded)
