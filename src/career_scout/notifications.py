"""Persistent local-first notification outbox, digests, quiet hours, and optional notify-send."""

from __future__ import annotations

import shutil
import subprocess
from datetime import datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from career_scout.models import now_utc, to_utc
from career_scout.sqlite_store import SqliteStore

MAX_DELIVERY_ATTEMPTS = 3


def is_quiet_hours(
    *,
    current_time: datetime,
    quiet_start: str | None,
    quiet_end: str | None,
    timezone_name: str = "UTC",
) -> bool:
    """Return True if ``current_time`` (converted to ``timezone_name``) falls within quiet hours."""
    if not quiet_start or not quiet_end:
        return False
    try:
        sh, sm = (int(x) for x in quiet_start.strip().split(":", 1))
        eh, em = (int(x) for x in quiet_end.strip().split(":", 1))
        start_t = time(sh, sm)
        end_t = time(eh, em)
    except (ValueError, TypeError):
        return False

    try:
        tz = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        tz = ZoneInfo("UTC")

    local_t = to_utc(current_time).astimezone(tz).time().replace(tzinfo=None)
    if start_t == end_t:
        return False
    if start_t < end_t:
        return start_t <= local_t < end_t
    # Overnight quiet window (e.g., 22:00 -> 07:00)
    return local_t >= start_t or local_t < end_t


def send_desktop_notification(
    title: str, body: str, *, timeout_s: float = 3.0
) -> tuple[bool, str | None]:
    """Send an optional Linux desktop notification via ``notify-send`` (argv only, no shell)."""
    binary = shutil.which("notify-send")
    if not binary:
        return False, "notify-send_unavailable"
    safe_title = " ".join(title.split())[:120]
    safe_body = " ".join(body.split())[:240]
    try:
        proc = subprocess.run(
            [binary, "--app-name=career-scout-mcp", safe_title, safe_body],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"{type(exc).__name__}"
    if proc.returncode != 0:
        err = (proc.stderr or f"exit_{proc.returncode}").strip()[:120]
        return False, err
    return True, None


class NotificationEngine:
    """Manages local outbox insertion, follow-up reminders, digests, and optional desktop delivery."""

    def __init__(self, store: SqliteStore) -> None:
        self._store = store

    def emit_event(
        self,
        *,
        dedup_key: str,
        event_type: str,
        title: str,
        body: str,
        search_id: str | None = None,
        payload: dict[str, Any] | None = None,
        current_time: datetime | None = None,
        desktop_sender: Any = send_desktop_notification,
    ) -> tuple[dict[str, Any], bool]:
        """Idempotently enqueue a local notification and optionally dispatch to desktop."""
        now_dt = to_utc(current_time) if current_time else now_utc()
        row, created = self._store.enqueue_notification(
            dedup_key=dedup_key,
            event_type=event_type,
            title=title,
            body=body,
            destination="local",
            search_id=search_id,
            payload=payload,
            delivery_status="delivered",
            created_at=now_dt,
        )
        if not created:
            return row, False

        prefs = self._store.get_notification_preferences()
        if prefs.get("desktop_enabled"):
            self._deliver_desktop(
                row["notification_id"],
                title=title,
                body=body,
                prefs=prefs,
                current_time=now_dt,
                desktop_sender=desktop_sender,
            )
        return row, True

    def _deliver_desktop(
        self,
        notification_id: str,
        *,
        title: str,
        body: str,
        prefs: dict[str, Any],
        current_time: datetime,
        desktop_sender: Any,
    ) -> None:
        if is_quiet_hours(
            current_time=current_time,
            quiet_start=prefs.get("quiet_hours_start"),
            quiet_end=prefs.get("quiet_hours_end"),
            timezone_name=prefs.get("timezone_name") or "UTC",
        ):
            self._store.record_notification_attempt(
                notification_id,
                destination="desktop",
                status="skipped_quiet_hours",
                delivery_status="deferred_quiet_hours",
                attempted_at=current_time,
            )
            return

        ok, err = desktop_sender(title, body)
        if ok:
            self._store.record_notification_attempt(
                notification_id,
                destination="desktop",
                status="sent",
                delivery_status="delivered",
                attempted_at=current_time,
            )
        else:
            self._store.record_notification_attempt(
                notification_id,
                destination="desktop",
                status="failed",
                delivery_status="failed",
                error=err,
                next_attempt_at=current_time + timedelta(minutes=15),
                attempted_at=current_time,
            )

    def retry_pending_desktop_deliveries(
        self,
        *,
        current_time: datetime | None = None,
        desktop_sender: Any = send_desktop_notification,
    ) -> int:
        """Retry deferred/failed desktop deliveries up to ``MAX_DELIVERY_ATTEMPTS``."""
        prefs = self._store.get_notification_preferences()
        if not prefs.get("desktop_enabled"):
            return 0
        now_dt = to_utc(current_time) if current_time else now_utc()
        now_iso = now_dt.isoformat()
        retried = 0
        for item in self._store.list_notifications(limit=100):
            if item.get("delivery_status") not in ("failed", "deferred_quiet_hours"):
                continue
            if int(item.get("attempt_count") or 0) >= MAX_DELIVERY_ATTEMPTS:
                continue
            nxt = item.get("next_attempt_at")
            if nxt and str(nxt) > now_iso:
                continue
            self._deliver_desktop(
                item["notification_id"],
                title=item["title"],
                body=item["body"],
                prefs=prefs,
                current_time=now_dt,
                desktop_sender=desktop_sender,
            )
            retried += 1
        return retried

    def emit_follow_up_reminders(
        self, *, current_time: datetime | None = None, due_within_days: int = 1
    ) -> int:
        """Emit idempotent local notifications for overdue/due-soon application follow-ups."""
        now_dt = to_utc(current_time) if current_time else now_utc()
        cutoff = now_dt + timedelta(days=due_within_days)
        date_bucket = now_dt.date().isoformat()
        emitted = 0
        for app in self._store.list_applications():
            if app.follow_up_at is None:
                continue
            if app.status in ("rejected", "ghosted", "dismissed", "offer"):
                continue
            fup = to_utc(app.follow_up_at)
            if fup <= cutoff:
                dedup_key = f"followup:{app.canonical_url}:{date_bucket}"
                _row, created = self.emit_event(
                    dedup_key=dedup_key,
                    event_type="follow_up_due",
                    title=f"Follow-up due: {app.title} at {app.company or 'Company'}",
                    body=app.next_action or f"Application status: {app.status}",
                    payload={"canonical_url": app.canonical_url, "status": app.status},
                    current_time=now_dt,
                )
                if created:
                    emitted += 1
        return emitted

    def generate_digest(
        self,
        *,
        period: str = "daily",
        current_time: datetime | None = None,
        emit_to_inbox: bool = True,
    ) -> dict[str, Any]:
        """Compile a daily or weekly digest of unread alerts and due follow-ups."""
        now_dt = to_utc(current_time) if current_time else now_utc()
        window_days = 7 if period == "weekly" else 1
        since_dt = now_dt - timedelta(days=window_days)
        since_iso = since_dt.isoformat()

        notifs = self._store.list_notifications(limit=200)
        recent = [
            n
            for n in notifs
            if n.get("event_type") != "digest"
            and str(n.get("created_at") or "") >= since_iso
        ]
        new_jobs = [n for n in recent if n.get("event_type") == "new_job"]
        review_jobs = [n for n in recent if n.get("event_type") == "review_job"]
        changes = [
            n
            for n in recent
            if n.get("event_type") in ("job_changed", "newly_eligible", "job_closed")
        ]
        followups = [n for n in recent if n.get("event_type") == "follow_up_due"]

        summary = {
            "period": period,
            "generated_at": now_dt.isoformat(),
            "since": since_iso,
            "new_jobs_count": len(new_jobs),
            "review_jobs_count": len(review_jobs),
            "changes_count": len(changes),
            "follow_ups_count": len(followups),
            "total_events": len(recent),
            "highlights": [
                {
                    "title": n["title"],
                    "event_type": n["event_type"],
                    "status": n["status"],
                }
                for n in recent[:15]
            ],
        }
        if emit_to_inbox and recent:
            bucket = now_dt.date().isoformat()
            dedup_key = f"digest:{period}:{bucket}"
            body = (
                f"{len(new_jobs)} new eligible job(s), {len(review_jobs)} review-required, "
                f"{len(changes)} update(s), {len(followups)} follow-up reminder(s)."
            )
            self.emit_event(
                dedup_key=dedup_key,
                event_type="digest",
                title=f"Career Scout {period.title()} Digest ({bucket})",
                body=body,
                payload=summary,
                current_time=now_dt,
            )
            self._store.update_notification_preferences(last_digest_at=now_dt)
        return summary
