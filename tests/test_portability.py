"""Tests for portable binary resolution via environment variables and PATH."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from career_scout.adapters.browser import BrowserAdapter, probe_browser_availability
from career_scout.adapters.exa import ExaAdapter


def _make_executable(path: Path) -> str:
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def test_exa_mcporter_env_override_and_missing_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_bin = _make_executable(tmp_path / "mcporter")
    monkeypatch.setenv("CAREER_SCOUT_MCPORTER_PATH", fake_bin)
    assert ExaAdapter()._mcporter_path == fake_bin

    monkeypatch.setenv("CAREER_SCOUT_MCPORTER_PATH", str(tmp_path / "missing"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(os.path, "isfile", lambda p: False)
    assert ExaAdapter()._mcporter_path is None


def test_browser_opencli_env_override_and_missing_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_bin = _make_executable(tmp_path / "opencli")
    monkeypatch.setenv("CAREER_SCOUT_OPENCLI_PATH", fake_bin)
    assert BrowserAdapter()._opencli_path == fake_bin

    monkeypatch.setenv("CAREER_SCOUT_OPENCLI_PATH", str(tmp_path / "missing"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(os.path, "isfile", lambda p: False)
    assert BrowserAdapter()._opencli_path is None


@pytest.mark.asyncio
async def test_probe_browser_availability_missing_binary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("CAREER_SCOUT_OPENCLI_PATH", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(os.path, "isfile", lambda p: False)
    available, reason = await probe_browser_availability()
    assert available is False
    assert "not found" in reason
