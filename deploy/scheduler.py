"""Deployment-owned daily scheduler for configured database backups."""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone

from database_backup.application.backup_databases import run_configured_backups


def next_run_at(now: datetime) -> datetime:
    """Return the next 03:00 UTC run time after an aware datetime."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Scheduler clock must be timezone-aware")
    current = now.astimezone(timezone.utc)
    target = current.replace(hour=3, minute=0, second=0, microsecond=0)
    if target <= current:
        target += timedelta(days=1)
    return target


def run_daily() -> None:
    """Run configured backups daily at 03:00 UTC without a privileged cron daemon."""
    while True:
        now = datetime.now(timezone.utc)
        target = next_run_at(now)
        time.sleep((target - now).total_seconds())
        try:
            run_configured_backups()
        except Exception:
            # A failed run is logged; the scheduler remains alive for tomorrow's run.
            logging.exception("Scheduled database backup failed")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    run_daily()
