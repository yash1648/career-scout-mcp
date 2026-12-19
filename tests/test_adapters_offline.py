"""Offline parser unit tests against saved fixtures."""

from pathlib import Path

import pytest

from career_scout.adapters.arbeitnow import ArbeitnowAdapter
from career_scout.adapters.freshersworld import FreshersworldAdapter
from career_scout.adapters.himalayas import HimalayasAdapter
from career_scout.adapters.jobicy import JobicyAdapter
from career_scout.adapters.remoteok import RemoteOKAdapter
from career_scout.adapters.remotive import RemotiveAdapter

FIXTURES = Path(__file__).parent / "fixtures"


class TestRemotiveAdapter:
    def test_parse_real_fixture(self):
        adapter = RemotiveAdapter()
        text = (FIXTURES / "api" / "remotive.json").read_text(encoding="utf-8")
        jobs = adapter.parse(text)

        assert len(jobs) == 13, f"Expected 13 jobs from fixture, got {len(jobs)}"
        for job in jobs:
            assert job.source == "remotive"
            assert job.url and job.url.startswith("http")
            assert job.title
            assert job.posted_at is not None, "All remotive jobs should have dates"
            assert len(job.description) <= 4096, "Description should be capped"


class TestArbeitnowAdapter:
    def test_parse_real_fixture(self):
        adapter = ArbeitnowAdapter()
        text = (FIXTURES / "api" / "arbeitnow.json").read_text(encoding="utf-8")
        jobs = adapter.parse(text)

        assert len(jobs) == 300, f"Expected 300 jobs from fixture, got {len(jobs)}"
        for job in jobs:
            assert job.source == "arbeitnow"
            assert job.url and job.url.startswith("http")
            assert job.title
            assert job.posted_at is not None


class TestJobicyAdapter:
    def test_parse_real_fixture(self):
        adapter = JobicyAdapter()
        text = (FIXTURES / "api" / "jobicy.json").read_text(encoding="utf-8")
        jobs = adapter.parse(text)

        assert len(jobs) == 50, f"Expected 50 jobs from fixture, got {len(jobs)}"
        for job in jobs:
            assert job.source == "jobicy"
            assert job.url and job.url.startswith("http")
            assert job.title


class TestRemoteOKAdapter:
    def test_parse_real_fixture(self):
        adapter = RemoteOKAdapter()
        text = (FIXTURES / "api" / "remoteok.json").read_text(encoding="utf-8")
        jobs = adapter.parse(text)

        # 99 job entries (1 legal notice skipped)
        assert len(jobs) == 99, f"Expected 99 jobs from fixture, got {len(jobs)}"
        for job in jobs:
            assert job.source == "remoteok"
            assert job.url and job.url.startswith("http")
            assert job.title

    def test_stats_tracked(self):
        adapter = RemoteOKAdapter()
        text = (FIXTURES / "api" / "remoteok.json").read_text(encoding="utf-8")
        adapter.parse(text)
        stats = adapter.last_stats
        assert stats.total == 100
        assert stats.job_entries == 99
        assert stats.skipped == 1
        assert stats.produced == 99


class TestHimalayasAdapter:
    def test_parse_real_fixture(self):
        adapter = HimalayasAdapter()
        text = (FIXTURES / "api" / "himalayas.json").read_text(encoding="utf-8")
        jobs = adapter.parse(text)

        assert len(jobs) == 20, f"Expected 20 jobs from fixture, got {len(jobs)}"
        for job in jobs:
            assert job.source == "himalayas"
            assert job.url and job.url.startswith("http")
            assert job.title
            assert job.posted_at is not None


class TestFreshersworldAdapter:
    def test_parse_real_fixture(self):
        adapter = FreshersworldAdapter()
        html = (FIXTURES / "http" / "freshersworld_java_developer.html").read_text(
            encoding="utf-8", errors="ignore"
        )
        jobs = adapter.parse(html)

        assert len(jobs) == 20, f"Expected 20 jobs from fixture, got {len(jobs)}"
        for job in jobs:
            assert job.source == "freshersworld"
            assert job.url and job.url.startswith("http")
            assert job.title


class TestAllAdapters:
    """Integration: all adapters yield dated, sourced, linked postings."""

    @pytest.mark.parametrize(
        "name,adapter_cls,fixture_path",
        [
            ("remotive", RemotiveAdapter, "api/remotive.json"),
            ("arbeitnow", ArbeitnowAdapter, "api/arbeitnow.json"),
            ("jobicy", JobicyAdapter, "api/jobicy.json"),
            ("remoteok", RemoteOKAdapter, "api/remoteok.json"),
            ("himalayas", HimalayasAdapter, "api/himalayas.json"),
            ("freshersworld", FreshersworldAdapter, "http/freshersworld_java_developer.html"),
        ],
    )
    def test_adapter_yields_valid_postings(self, name, adapter_cls, fixture_path):
        adapter = adapter_cls()
        full = FIXTURES / fixture_path
        if fixture_path.endswith(".json"):
            text = full.read_text(encoding="utf-8")
        else:
            text = full.read_text(encoding="utf-8", errors="ignore")

        jobs = adapter.parse(text)
        assert len(jobs) > 0, f"{name}: no jobs parsed"
        for job in jobs:
            assert job.source == name, f"{name}: missing source"
            assert job.url and job.url.startswith("http"), f"{name}: missing/invalid url"
            assert job.title, f"{name}: missing title"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
