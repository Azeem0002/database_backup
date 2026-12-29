"""Durable control-plane state for scheduled backup operations."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from uuid import uuid4

_lock = Lock()


def _database_path() -> Path:
    """Resolve a mounted state path so restart recovery and history survive restarts."""
    value = os.environ.get("DATABASE_BACKUP_STATE_PATH", "/var/lib/database_backup/control.sqlite3").strip()
    if not value:
        raise RuntimeError("DATABASE_BACKUP_STATE_PATH is required")
    path = Path(value)
    if path.is_symlink():
        raise RuntimeError("DATABASE_BACKUP_STATE_PATH cannot be a symbolic link")
    return path


def _connect() -> sqlite3.Connection:
    path = _database_path()
    parent_exists = path.parent.exists()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not parent_exists:
        os.chmod(path.parent, 0o700)
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    os.close(descriptor)
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    connection = sqlite3.connect(path, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=FULL")
    connection.execute(
        "CREATE TABLE IF NOT EXISTS backup_jobs ("
        "id TEXT PRIMARY KEY, kind TEXT NOT NULL, status TEXT NOT NULL, "
        "started_at TEXT NOT NULL, completed_at TEXT, artifact_keys TEXT NOT NULL DEFAULT '[]', "
        "error_type TEXT, retention_days INTEGER, failure_notification_sent INTEGER NOT NULL DEFAULT 0)"
    )
    job_columns = {row[1] for row in connection.execute("PRAGMA table_info(backup_jobs)")}
    if "failure_notification_sent" not in job_columns:
        connection.execute("ALTER TABLE backup_jobs ADD COLUMN failure_notification_sent INTEGER NOT NULL DEFAULT 0")
    connection.execute(
        "CREATE TABLE IF NOT EXISTS backup_policy ("
        "id INTEGER PRIMARY KEY CHECK (id = 1), enabled INTEGER NOT NULL, "
        "schedule_hour_utc INTEGER NOT NULL, retention_days INTEGER NOT NULL, "
        "weekly_retention_days INTEGER NOT NULL DEFAULT 56, "
        "monthly_retention_days INTEGER NOT NULL DEFAULT 365, updated_at TEXT NOT NULL)"
    )
    # Add retention tiers to existing durable state without discarding its schedule.
    policy_columns = {row[1] for row in connection.execute("PRAGMA table_info(backup_policy)")}
    if "weekly_retention_days" not in policy_columns:
        connection.execute("ALTER TABLE backup_policy ADD COLUMN weekly_retention_days INTEGER NOT NULL DEFAULT 56")
    if "monthly_retention_days" not in policy_columns:
        connection.execute("ALTER TABLE backup_policy ADD COLUMN monthly_retention_days INTEGER NOT NULL DEFAULT 365")
    connection.execute(
        "INSERT OR IGNORE INTO backup_policy "
        "(id, enabled, schedule_hour_utc, retention_days, weekly_retention_days, monthly_retention_days, updated_at) "
        "VALUES (1, 1, 3, 14, 56, 365, ?) ",
        (datetime.now(timezone.utc).isoformat(),),
    )
    connection.commit()
    return connection


def initialize_control_store() -> None:
    """Create state tables and fail visibly if the durable mount is unavailable."""
    with _lock:
        connection = _connect()
        try:
            # A job left running across process restart did not confirm completion.
            interrupted_at = datetime.now(timezone.utc).isoformat()
            # A production restore may have reached Supabase before the process died.
            # Keep it blocked for explicit owner reconciliation; never auto-resume backups.
            connection.execute(
                "UPDATE backup_jobs SET status='reconciliation_required', error_type='restore_outcome_unknown' "
                "WHERE kind='production_restore' AND status='running'",
            )
            connection.execute(
                "UPDATE backup_jobs SET status='failed', completed_at=?, error_type='process_interrupted' "
                "WHERE status IN ('queued', 'running') AND kind!='production_restore'",
                (interrupted_at,),
            )
            connection.commit()
        finally:
            connection.close()


def create_backup_job(kind: str, retention_days: int) -> str:
    """Persist intent before launching a manual or scheduled backup operation."""
    job_id = str(uuid4())
    connection = _connect()
    try:
        connection.execute(
            "INSERT INTO backup_jobs(id, kind, status, started_at, retention_days) VALUES (?, ?, 'queued', ?, ?)",
            (job_id, kind, datetime.now(timezone.utc).isoformat(), retention_days),
        )
        connection.commit()
    finally:
        connection.close()
    return job_id


def create_scheduled_job_for_today(retention_days: int) -> str | None:
    """Create at most one durable scheduled run per UTC date across restarts."""
    today = datetime.now(timezone.utc).date().isoformat()
    connection = _connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        prefix = f"scheduled:{today}:"
        attempts = connection.execute(
            "SELECT kind, status FROM backup_jobs WHERE kind LIKE ? ORDER BY started_at DESC",
            (f"{prefix}%",),
        ).fetchall()
        if any(row["status"] in {"queued", "running", "succeeded"} for row in attempts):
            connection.commit()
            return None
        # Retry failed/interrupted daily runs, but cap attempts to avoid an endless loop.
        attempt_number = len(attempts) + 1
        if attempt_number > 3:
            connection.commit()
            return None
        job_id = str(uuid4())
        connection.execute(
            "INSERT INTO backup_jobs(id, kind, status, started_at, retention_days) VALUES (?, ?, 'queued', ?, ?)",
            (job_id, f"{prefix}{attempt_number}", datetime.now(timezone.utc).isoformat(), retention_days),
        )
        connection.commit()
        return job_id
    finally:
        connection.close()


def mark_backup_job_running(job_id: str) -> None:
    connection = _connect()
    try:
        connection.execute("UPDATE backup_jobs SET status='running' WHERE id=? AND status='queued'", (job_id,))
        connection.commit()
    finally:
        connection.close()


def finish_backup_job(
    job_id: str, *, artifact_keys: list[str], error_type: str | None = None,
    accepted: bool = False,
) -> None:
    """Record only confirmed backup output; retain a safe error category, never provider text."""
    connection = _connect()
    try:
        connection.execute(
            "UPDATE backup_jobs SET status=?, completed_at=?, artifact_keys=?, error_type=? WHERE id=?",
            ("failed" if error_type else "accepted" if accepted else "succeeded", datetime.now(timezone.utc).isoformat(),
             json.dumps(artifact_keys), error_type, job_id),
        )
        connection.commit()
    finally:
        connection.close()


def mark_production_restore_reconciliation_required(job_id: str) -> None:
    """Keep automatic backups blocked when the provider restore outcome is uncertain."""
    connection = _connect()
    try:
        connection.execute(
            "UPDATE backup_jobs SET status='reconciliation_required', error_type='restore_outcome_unknown' "
            "WHERE id=? AND kind='production_restore' AND status='running'",
            (job_id,),
        )
        connection.commit()
    finally:
        connection.close()


def confirm_production_restore(job_id: str) -> bool:
    """Mark an accepted asynchronous PITR job complete only after owner verification."""
    connection = _connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        cursor = connection.execute(
            "UPDATE backup_jobs SET status='succeeded', completed_at=? "
            "WHERE id=? AND kind='production_restore' AND status IN ('accepted', 'reconciliation_required')",
            (datetime.now(timezone.utc).isoformat(), job_id),
        )
        connection.commit()
        return cursor.rowcount == 1
    finally:
        connection.close()


def list_backup_jobs(limit: int = 100) -> list[dict[str, object]]:
    """Return bounded backup history without database URLs or object-store credentials."""
    connection = _connect()
    try:
        rows = connection.execute(
            "SELECT id, kind, status, started_at, completed_at, artifact_keys, error_type, retention_days, "
            "failure_notification_sent "
            "FROM backup_jobs ORDER BY started_at DESC LIMIT ?", (max(1, min(limit, 200)),),
        ).fetchall()
        return [{**dict(row), "artifact_keys": json.loads(row["artifact_keys"]),
                 "failure_notification_sent": bool(row["failure_notification_sent"])} for row in rows]
    finally:
        connection.close()


def mark_failure_notification_sent(job_id: str) -> None:
    """Stop retrying only after Secure Login confirms its durable owner notice was saved."""
    connection = _connect()
    try:
        connection.execute(
            "UPDATE backup_jobs SET failure_notification_sent=1 WHERE id=? AND status='failed'",
            (job_id,),
        )
        connection.commit()
    finally:
        connection.close()


def list_pending_failure_notifications(limit: int = 100) -> list[dict[str, object]]:
    """Return the oldest unacknowledged failure notices so retries cannot starve."""
    connection = _connect()
    try:
        rows = connection.execute(
            "SELECT id, kind, status, error_type, failure_notification_sent FROM backup_jobs "
            "WHERE status='failed' AND failure_notification_sent=0 ORDER BY started_at ASC LIMIT ?",
            (max(1, min(limit, 200)),),
        ).fetchall()
        return [{**dict(row), "failure_notification_sent": bool(row["failure_notification_sent"])} for row in rows]
    finally:
        connection.close()


def get_backup_job(job_id: str) -> dict[str, object] | None:
    """Read one durable job by its opaque UUID for failure-notification delivery."""
    connection = _connect()
    try:
        row = connection.execute(
            "SELECT id, kind, status, error_type, failure_notification_sent FROM backup_jobs WHERE id=?",
            (job_id,),
        ).fetchone()
        return ({**dict(row), "failure_notification_sent": bool(row["failure_notification_sent"])}
                if row else None)
    finally:
        connection.close()


def _read_job(row: sqlite3.Row | None) -> dict[str, object] | None:
    if not row:
        return None
    return {
        **dict(row), "artifact_keys": json.loads(row["artifact_keys"]),
        "failure_notification_sent": bool(row["failure_notification_sent"]),
    }


def get_latest_backup_job(kind: str) -> dict[str, object] | None:
    """Get persistent success, failure or restore summary independent of history page size."""
    connection = _connect()
    try:
        if kind == "last_success":
            row = connection.execute(
                "SELECT * FROM backup_jobs WHERE status='succeeded' "
                "AND kind NOT IN ('production_restore', 'staging_restore') ORDER BY completed_at DESC LIMIT 1"
            ).fetchone()
        elif kind == "last_failure":
            row = connection.execute(
                "SELECT * FROM backup_jobs WHERE status='failed' ORDER BY completed_at DESC LIMIT 1"
            ).fetchone()
        elif kind == "last_restore":
            row = connection.execute(
                "SELECT * FROM backup_jobs WHERE kind='production_restore' ORDER BY started_at DESC LIMIT 1"
            ).fetchone()
        else:
            raise ValueError("Unknown backup summary selector")
        return _read_job(row)
    finally:
        connection.close()


def get_backup_policy() -> dict[str, object]:
    """Read the schedule and retention settings used by the independent worker."""
    connection = _connect()
    try:
        row = connection.execute(
            "SELECT enabled, schedule_hour_utc, retention_days, weekly_retention_days, "
            "monthly_retention_days, updated_at FROM backup_policy WHERE id=1"
        ).fetchone()
        return {"enabled": bool(row["enabled"]), "schedule_hour_utc": row["schedule_hour_utc"],
                "retention_days": row["retention_days"],
                "weekly_retention_days": row["weekly_retention_days"],
                "monthly_retention_days": row["monthly_retention_days"],
                "updated_at": row["updated_at"]}
    finally:
        connection.close()


def update_backup_policy(
    *, enabled: bool, schedule_hour_utc: int, retention_days: int,
    weekly_retention_days: int = 56, monthly_retention_days: int = 365,
) -> dict[str, object]:
    """Commit a validated policy atomically before the scheduler observes it."""
    if (
        not 0 <= schedule_hour_utc <= 23
        or not 2 <= retention_days <= 3650
        or not 7 <= weekly_retention_days <= 3650
        or not 30 <= monthly_retention_days <= 3650
        or weekly_retention_days < retention_days
        or monthly_retention_days < weekly_retention_days
    ):
        raise ValueError("Backup schedule or retention is outside supported bounds")
    connection = _connect()
    try:
        connection.execute(
            "UPDATE backup_policy SET enabled=?, schedule_hour_utc=?, retention_days=?, "
            "weekly_retention_days=?, monthly_retention_days=?, updated_at=? WHERE id=1",
            (int(enabled), schedule_hour_utc, retention_days, weekly_retention_days,
             monthly_retention_days, datetime.now(timezone.utc).isoformat()),
        )
        connection.commit()
    finally:
        connection.close()
    return get_backup_policy()
