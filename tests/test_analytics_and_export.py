"""Offline tests for funnel analytics, response latency, and safe tracker export."""

from __future__ import annotations

import csv
import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest

from career_scout import server
from career_scout.store import (
    ApplicationEntry,
    ApplicationStatus,
    close_store_connections,
    save_application,
)


@pytest.mark.asyncio
async def test_analyze_application_outcomes_funnel_latency_and_breakdowns(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(server, "resolve_cache_root", lambda *_args: tmp_path)
    try:
        # Empty tracker -> latency None
        empty = await server.analyze_application_outcomes()
        assert empty["latency"]["median_days_to_response"] is None
        assert empty["latency"]["response_sample_size"] == 0

        # App 1: applied day 0 -> interview day 4 (skipped acknowledged/assessment), then rollback -> saved
        u1 = "https://jobs.example/1"
        save_application(
            ApplicationEntry(
                canonical_url=u1,
                source="remotive",
                title="Role 1",
                status=ApplicationStatus.APPLIED,
                profile_name="backend",
                updated_at=datetime(2026, 12, 1, tzinfo=UTC),
            ),
            root=tmp_path,
        )
        save_application(
            ApplicationEntry(
                canonical_url=u1,
                source="remotive",
                title="Role 1",
                status=ApplicationStatus.INTERVIEW,
                profile_name="backend",
                updated_at=datetime(2026, 12, 5, tzinfo=UTC),
            ),
            root=tmp_path,
        )
        save_application(
            ApplicationEntry(
                canonical_url=u1,
                source="remotive",
                title="Role 1",
                status=ApplicationStatus.SAVED,
                profile_name="backend",
                updated_at=datetime(2026, 12, 6, tzinfo=UTC),
            ),
            root=tmp_path,
        )

        # App 2 & 3: applied -> acknowledged (2 days, 6 days)
        for idx, days in ((2, 2), (3, 6)):
            u = f"https://jobs.example/{idx}"
            save_application(
                ApplicationEntry(
                    canonical_url=u,
                    source="greenhouse:acme",
                    title=f"Role {idx}",
                    status=ApplicationStatus.APPLIED,
                    profile_name="backend",
                    updated_at=datetime(2026, 12, 1, tzinfo=UTC),
                ),
                root=tmp_path,
            )
            save_application(
                ApplicationEntry(
                    canonical_url=u,
                    source="greenhouse:acme",
                    title=f"Role {idx}",
                    status=ApplicationStatus.ACKNOWLEDGED,
                    profile_name="backend",
                    updated_at=datetime(2026, 12, 1 + days, tzinfo=UTC),
                ),
                root=tmp_path,
            )

        res = await server.analyze_application_outcomes()
        assert res["funnel"]["applied"] == 3
        assert res["funnel"]["interview"] == 1
        assert res["funnel"]["acknowledged"] == 2
        assert res["funnel"]["saved"] == 1
        assert res["latency"]["response_sample_size"] == 3
        # Latencies: 4.0, 2.0, 6.0 -> median 4.0
        assert res["latency"]["median_days_to_response"] == 4.0
        assert res["latency"]["interview_sample_size"] == 1
        assert res["latency"]["median_days_to_interview"] == 4.0
        assert res["by_source"]["greenhouse:acme"]["low_sample_size"] is True
        assert res["by_profile"]["backend"]["low_sample_size"] is True
    finally:
        close_store_connections()


@pytest.mark.asyncio
async def test_export_applications_csv_formula_injection_markdown_and_security(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cache_dir = tmp_path / "cache"
    export_root = tmp_path / "exports"
    outside_dir = tmp_path / "outside"
    export_root.mkdir()
    outside_dir.mkdir()
    symlink_dir = export_root / "sym"
    symlink_dir.symlink_to(outside_dir)

    monkeypatch.setattr(server, "resolve_cache_root", lambda *_args: cache_dir)
    monkeypatch.setenv("CAREER_SCOUT_EXPORT_DIR", str(export_root))

    try:
        payloads = [
            ("=1+1", "Role A", "notes | pipe\nnewline"),
            ("+CMD|' /C calc'!A0", "Role B", " -2*3"),
            (" @SUM(1,1)", "Role C", "\t=1+1"),
            ("＝1+1", "Role D", "normal"),
        ]
        for idx, (comp, title, notes) in enumerate(payloads):
            save_application(
                ApplicationEntry(
                    canonical_url=f"https://jobs.example/exp/{idx}",
                    source="remotive",
                    company=comp,
                    title=title,
                    status=ApplicationStatus.APPLIED,
                    notes=notes,
                    next_action="Follow | up\nsoon",
                    profile_name="backend",
                ),
                root=cache_dir,
            )

        # Reject traversal, symlink, and bad filename
        trav = await server.export_applications(
            format="csv", output_dir=str(export_root / ".." / "outside")
        )
        assert trav["success"] is False
        sym = await server.export_applications(
            format="csv", output_dir=str(symlink_dir)
        )
        assert sym["success"] is False
        bad_fn = await server.export_applications(format="csv", filename="../evil.csv")
        assert bad_fn["success"] is False
        bad_ext = await server.export_applications(format="csv", filename="tracker.md")
        assert bad_ext["success"] is False

        # Valid CSV export with CWE-1236 neutralization and 0600 permissions
        csv_res = await server.export_applications(format="csv", filename="tracker.csv")
        assert csv_res["success"] is True
        csv_path = Path(csv_res["path"])
        assert stat.S_IMODE(csv_path.stat().st_mode) == 0o600
        rows = list(csv.reader(csv_path.read_text(encoding="utf-8").splitlines()))
        assert len(rows) == 5
        companies = {r[0] for r in rows[1:]}
        assert "'=1+1" in companies
        assert "'+CMD|' /C calc'!A0" in companies
        assert "' @SUM(1,1)" in companies
        assert "'＝1+1" in companies
        notes_col = {r[10] for r in rows[1:]}
        assert "' -2*3" in notes_col
        assert "'\t=1+1" in notes_col

        # Valid Markdown export with pipe & newline escaping
        md_res = await server.export_applications(
            format="markdown", filename="tracker.md"
        )
        assert md_res["success"] is True
        md_text = Path(md_res["path"]).read_text(encoding="utf-8")
        assert "Follow \\| up soon" in md_text
        assert "Total tracked: **4**" in md_text

        tools = {t.name: t for t in await server.mcp.list_tools()}
        ann = tools["export_applications"].annotations
        assert (
            ann.read_only_hint,
            ann.idempotent_hint,
            ann.destructive_hint,
            ann.open_world_hint,
        ) == (False, True, True, False)
        assert "ctx" not in (
            (tools["export_applications"].input_schema or {}).get("properties") or {}
        )
    finally:
        close_store_connections()
