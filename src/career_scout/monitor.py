"""Persistent local-first monitoring scheduler and opportunity change detector."""

from __future__ import annotations

import asyncio
import hashlib
import random
import signal
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from career_scout.dedup import deduplicate_jobs
from career_scout.models import JobPosting, ResumeProfile, now_utc, to_utc
from career_scout.notifications import NotificationEngine
from career_scout.rank import rank_jobs
from career_scout.sqlite_store import SqliteStore

SearchFetcher = Callable[[dict[str, Any]], Awaitable[tuple[list[JobPosting], bool]]]


def compute_job_content_hash(job: JobPosting) -> str:
    """Compute a deterministic hash over material opportunity fields."""
    blob = "|".join(
        [
            job.title.strip().lower(),
            (job.company or "").strip().lower(),
            ",".join(sorted(loc.strip().lower() for loc in job.locations)),
            str(job.is_remote),
            (job.salary_text or "").strip().lower(),
            (job.description or "")[:2000].strip().lower(),
        ]
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:24]


@dataclass(slots=True)
class ChangeDetectionSummary:
    """Counts and events detected during one saved-search monitoring run."""

    is_baseline_run: bool
    jobs_fetched: int = 0
    new_count: int = 0
    review_count: int = 0
    changed_count: int = 0
    newly_eligible_count: int = 0
    closed_count: int = 0
    notifications_emitted: int = 0
    events: list[dict[str, Any]] = field(default_factory=list)


def _resolve_profile_for_search(
    store: SqliteStore, profile_name: str
) -> ResumeProfile | None:
    loaded = store.load_profile(profile_name) or store.load_latest_profile()
    if loaded is not None:
        return ResumeProfile.model_validate(loaded[0])
    return None


def process_search_observations(
    *,
    store: SqliteStore,
    notifications: NotificationEngine,
    search: dict[str, Any],
    jobs: list[JobPosting],
    partial_or_failed: bool,
    current_time: datetime | None = None,
) -> ChangeDetectionSummary:
    """Diff ranked opportunities against prior ``search_observations`` and emit alerts."""
    now_dt = to_utc(current_time) if current_time else now_utc()
    search_id = str(search["search_id"])
    is_baseline = not bool(search.get("baseline_completed"))
    suppress_baseline_alerts = is_baseline and not bool(search.get("initial_digest"))

    deduped, _ = deduplicate_jobs(jobs)
    prior_obs = store.get_search_observations(search_id)
    profile = _resolve_profile_for_search(
        store, str(search.get("profile_name") or "default")
    )

    ranked_entries: list[tuple[JobPosting, str, float]] = []
    if profile is not None and profile.is_usable:
        report = rank_jobs(profile, deduped, now=now_dt)
        min_score = float(search.get("min_score") or 0.0)
        for entry in report.ranked:
            if entry.fit.score >= min_score:
                ranked_entries.append(
                    (entry.job, entry.fit.eligibility, entry.fit.score)
                )
    else:
        for job in deduped:
            ranked_entries.append((job, "unknown", 0.0))

    summary = ChangeDetectionSummary(
        is_baseline_run=is_baseline,
        jobs_fetched=len(deduped),
    )

    for job, eligibility, score in ranked_entries:
        c_url = job.canonical_url
        c_hash = compute_job_content_hash(job)
        prev = prior_obs.get(c_url)

        # Save/update job in SQLite cache (preserving lifecycle)
        job_key = hashlib.sha256(f"{job.source}:{c_url}".encode()).hexdigest()[:24]
        store.save_job(job_key, job, cached_at=now_dt)

        if prev is None:
            if eligibility == "eligible":
                summary.new_count += 1
                if not suppress_baseline_alerts and search.get("notify_on_new", True):
                    _r, created = notifications.emit_event(
                        dedup_key=f"new_job:{search_id}:{c_url}",
                        event_type="new_job",
                        title=f"New match: {job.title} at {job.company or 'Company'}",
                        body=f"Search '{search['name']}' | Score {score:.1f} | {', '.join(job.locations) or 'Location unspecified'}",
                        search_id=search_id,
                        payload={
                            "url": job.url,
                            "score": score,
                            "eligibility": eligibility,
                        },
                        current_time=now_dt,
                    )
                    if created:
                        summary.notifications_emitted += 1
            elif eligibility == "unknown" and search.get("include_review_required"):
                summary.review_count += 1
                if not suppress_baseline_alerts and search.get("notify_on_review"):
                    _r, created = notifications.emit_event(
                        dedup_key=f"review_job:{search_id}:{c_url}",
                        event_type="review_job",
                        title=f"[Review Eligibility] {job.title} at {job.company or 'Company'}",
                        body=f"Search '{search['name']}' | Eligibility unconfirmed (unknown) | Score {score:.1f}",
                        search_id=search_id,
                        payload={
                            "url": job.url,
                            "score": score,
                            "eligibility": "unknown",
                        },
                        current_time=now_dt,
                    )
                    if created:
                        summary.notifications_emitted += 1
        else:
            if prev.get("eligibility") != "eligible" and eligibility == "eligible":
                summary.newly_eligible_count += 1
                if search.get("notify_on_new", True):
                    _r, created = notifications.emit_event(
                        dedup_key=f"newly_eligible:{search_id}:{c_url}",
                        event_type="newly_eligible",
                        title=f"Now eligible: {job.title} at {job.company or 'Company'}",
                        body=f"Search '{search['name']}' | Previously {prev.get('eligibility')}, now eligible.",
                        search_id=search_id,
                        payload={"url": job.url, "score": score},
                        current_time=now_dt,
                    )
                    if created:
                        summary.notifications_emitted += 1
            elif prev.get("content_hash") and prev.get("content_hash") != c_hash:
                summary.changed_count += 1
                if search.get("notify_on_change"):
                    _r, created = notifications.emit_event(
                        dedup_key=f"job_changed:{search_id}:{c_url}:{c_hash}",
                        event_type="job_changed",
                        title=f"Updated listing: {job.title} at {job.company or 'Company'}",
                        body=f"Search '{search['name']}' | Material posting details changed.",
                        search_id=search_id,
                        payload={"url": job.url, "content_hash": c_hash},
                        current_time=now_dt,
                    )
                    if created:
                        summary.notifications_emitted += 1

        store.upsert_search_observation(
            search_id=search_id,
            canonical_url=c_url,
            job_key=job_key,
            content_hash=c_hash,
            eligibility=eligibility,
            score=score,
            observed_at=now_dt,
        )

    # Only mark closures if explicitly confirmed closed in DB (never from missing feed items or partial runs)
    if not partial_or_failed:
        for c_url, obs in prior_obs.items():
            jk = obs.get("job_key")
            if not jk:
                continue
            row = store._conn.execute(
                "SELECT verify_status, closed_at FROM jobs WHERE key = ?",
                (jk,),
            ).fetchone()
            if row and (
                row["verify_status"] == "confirmed_closed"
                or row["closed_at"] is not None
            ):
                summary.closed_count += 1

    return summary


async def default_search_fetcher(
    search: dict[str, Any],
) -> tuple[list[JobPosting], bool]:
    """Execute one saved search through the standard ``server._search_all_portals`` pipeline."""
    from career_scout import server

    filters: dict[str, Any] = {}
    if search.get("location"):
        filters["location"] = search["location"]
    res = await server._search_all_portals(
        search["query"],
        filters or None,
        include_optional=False,
        include_web_search=False,
        strict_query=True,
    )
    partial = not res.success or any(
        h.status not in ("ok", "empty") for h in res.source_health
    )
    return res.jobs, partial


class MonitoringWorker:
    """Asynchronous persistent monitoring worker with expiring leases and graceful shutdown."""

    def __init__(
        self,
        store: SqliteStore,
        *,
        fetcher: SearchFetcher = default_search_fetcher,
        worker_id: str | None = None,
        lease_ttl_seconds: int = 300,
        max_concurrency: int = 2,
        poll_interval_seconds: float = 30.0,
    ) -> None:
        self.store = store
        self.notifications = NotificationEngine(store)
        self.fetcher = fetcher
        self.worker_id = worker_id or f"worker-{uuid.uuid4().hex[:8]}"
        self.lease_ttl_seconds = lease_ttl_seconds
        self.max_concurrency = max(1, max_concurrency)
        self.poll_interval_seconds = max(0.05, poll_interval_seconds)
        self._stop_event = asyncio.Event()

    def request_stop(self) -> None:
        self._stop_event.set()

    async def run_search_once(
        self, search: dict[str, Any], *, current_time: datetime | None = None
    ) -> dict[str, Any]:
        """Acquire lease, fetch, diff observations, emit alerts, and update schedule."""
        now_dt = to_utc(current_time) if current_time else now_utc()
        search_id = str(search["search_id"])
        if not self.store.acquire_search_lease(
            search_id,
            self.worker_id,
            ttl_seconds=self.lease_ttl_seconds,
            current_time=now_dt,
        ):
            return {"search_id": search_id, "status": "skipped_leased"}

        run_id = f"run-{uuid.uuid4().hex[:12]}"
        self.store.record_monitoring_run_start(
            run_id, search_id, self.worker_id, started_at=now_dt
        )
        try:
            jobs, partial = await self.fetcher(search)
            commit_dt = to_utc(current_time) if current_time else now_utc()
            if not self.store.verify_search_lease(
                search_id, self.worker_id, current_time=commit_dt
            ):
                self.store.finish_monitoring_run(
                    run_id,
                    status="stale_lease_lost",
                    error="lease_lost_before_commit",
                    finished_at=commit_dt,
                )
                return {
                    "search_id": search_id,
                    "run_id": run_id,
                    "status": "stale_lease_lost",
                }
            summary = process_search_observations(
                store=self.store,
                notifications=self.notifications,
                search=search,
                jobs=jobs,
                partial_or_failed=partial,
                current_time=now_dt,
            )
            status = "partial" if partial else "completed"
            self.store.finish_monitoring_run(
                run_id,
                status=status,
                jobs_fetched=summary.jobs_fetched,
                new_count=summary.new_count,
                changed_count=summary.changed_count,
                closed_count=summary.closed_count,
                newly_eligible_count=summary.newly_eligible_count,
                finished_at=now_dt,
            )
            self.store.update_saved_search_schedule(
                search_id,
                success=not partial,
                interval_minutes=int(search.get("interval_minutes") or 360),
                baseline_completed=True,
                current_time=now_dt,
            )
            return {
                "search_id": search_id,
                "run_id": run_id,
                "status": status,
                "jobs_fetched": summary.jobs_fetched,
                "new_count": summary.new_count,
                "notifications_emitted": summary.notifications_emitted,
            }
        except asyncio.CancelledError:
            self.store.finish_monitoring_run(
                run_id, status="cancelled", error="worker_cancelled"
            )
            raise
        except Exception as exc:  # noqa: BLE001
            self.store.finish_monitoring_run(
                run_id, status="failed", error=f"{type(exc).__name__}: {exc}"
            )
            self.store.update_saved_search_schedule(
                search_id,
                success=False,
                interval_minutes=int(search.get("interval_minutes") or 360),
                current_time=now_dt,
            )
            return {"search_id": search_id, "run_id": run_id, "status": "failed"}
        finally:
            self.store.release_search_lease(search_id, self.worker_id)

    async def run_due_once(
        self, *, current_time: datetime | None = None
    ) -> dict[str, Any]:
        """Execute all currently due saved searches once with bounded concurrency."""
        now_dt = to_utc(current_time) if current_time else now_utc()
        due = self.store.list_due_saved_searches(current_time=now_dt)
        sem = asyncio.Semaphore(self.max_concurrency)

        async def _bounded(s: dict[str, Any]) -> dict[str, Any]:
            async with sem:
                return await self.run_search_once(s, current_time=now_dt)

        run_results = await asyncio.gather(*(_bounded(s) for s in due))
        follow_ups = self.notifications.emit_follow_up_reminders(current_time=now_dt)
        return {
            "worker_id": self.worker_id,
            "due_count": len(due),
            "runs": run_results,
            "follow_up_reminders_emitted": follow_ups,
        }

    async def run_forever(self) -> None:
        """Poll for due searches until ``request_stop()`` or SIGINT/SIGTERM."""
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self.request_stop)
            except (NotImplementedError, RuntimeError):
                pass

        while not self._stop_event.is_set():
            await self.run_due_once()
            jitter = random.uniform(0.0, min(1.0, self.poll_interval_seconds * 0.1))
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self.poll_interval_seconds + jitter,
                )
            except TimeoutError:
                continue
