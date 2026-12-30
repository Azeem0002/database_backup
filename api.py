"""Authenticated HTTP control boundary for Secure Login's database backups."""

from __future__ import annotations

import hmac
import logging
import os
import re
import subprocess
import time
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from collections.abc import AsyncIterator
from threading import Lock, Thread
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request as URLRequest, urlopen

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .adapters.backup_catalog import (
    configure_backup_retention_tiers,
    create_encrypted_backup_download_url,
    list_backup_objects,
    preserve_scheduled_backup_tiers,
    restore_backup_to_staging,
    verify_backup_object,
)
from .adapters.control_store import (
    create_backup_job,
    create_scheduled_job_for_today,
    confirm_production_restore,
    finish_backup_job,
    get_backup_job,
    get_latest_backup_job,
    get_backup_policy,
    initialize_control_store,
    list_backup_jobs,
    list_pending_failure_notifications,
    mark_failure_notification_sent,
    mark_backup_job_running,
    mark_production_restore_reconciliation_required,
    update_backup_policy,
)
from .application.backup_databases import run_configured_backups
from .adapters.supabase_backup_adapter import (
    SupabaseBackupUnavailable,
    list_supabase_backups,
    restore_supabase_backup,
)

_job_lock = Lock()
_recent_auth_failures: dict[str, list[float]] = {}
_logger = logging.getLogger(__name__)
_scheduler_last_tick: float | None = None


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    global _scheduler_last_tick
    initialize_control_store()
    _scheduler_last_tick = time.monotonic()
    Thread(target=_scheduler_loop, name="database-backup-scheduler", daemon=True).start()
    yield


app = FastAPI(title="database_backup control API", lifespan=lifespan)


class BackupPolicyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    schedule_hour_utc: int = Field(ge=0, le=23)
    retention_days: int = Field(ge=2, le=3650)
    weekly_retention_days: int = Field(default=56, ge=7, le=3650)
    monthly_retention_days: int = Field(default=365, ge=30, le=3650)


class VerifyBackupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=20, max_length=1024)


class DownloadBackupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=20, max_length=1024)


class ProductionRestoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    backup_id: str = Field(min_length=1, max_length=32, pattern=r"^[0-9]+$")
    confirmation: str = Field(min_length=1, max_length=64)


class StagingRestoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=20, max_length=1024)
    database_name: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")
    confirmation: str = Field(min_length=1, max_length=64)


def _require_service_token(authorization: str | None) -> None:
    expected = os.environ.get("DATABASE_BACKUP_SECURE_LOGIN_API_TOKEN", "").strip()
    if len(expected) < 32:
        raise HTTPException(status_code=503, detail="Secure Login backup API is not configured")
    scheme, separator, supplied = (authorization or "").partition(" ")
    if not separator or scheme.casefold() != "bearer" or not supplied or len(supplied) > 512:
        raise HTTPException(status_code=401, detail="Service authentication failed", headers={"WWW-Authenticate": "Bearer"})
    if not hmac.compare_digest(supplied.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Service authentication failed", headers={"WWW-Authenticate": "Bearer"})


def _execute_backup_job(job_id: str, retention_days: int, *, scheduled: bool = False) -> None:
    """Run the configured operation and persist a terminal state for CC polling."""
    mark_backup_job_running(job_id)
    stage = "load_policy"
    try:
        policy = get_backup_policy()
        stage = "configure_retention_tiers"
        configure_backup_retention_tiers(
            daily_days=retention_days,
            weekly_days=int(policy["weekly_retention_days"]),
            monthly_days=int(policy["monthly_retention_days"]),
        )
        stage = "create_and_upload_backup"
        keys = run_configured_backups(retention_days=retention_days)
        preserved_keys: list[str] = []
        if scheduled:
            stage = "preserve_scheduled_backup_tiers"
            preserved_keys = preserve_scheduled_backup_tiers(keys)
        stage = "verify_remote_artifacts"
        for key in [*keys, *preserved_keys]:
            result = verify_backup_object(key)
            if not result["verified"]:
                raise RuntimeError("Remote backup artifact failed integrity verification")
        stage = "persist_success"
        finish_backup_job(job_id, artifact_keys=[*keys, *preserved_keys])
    except Exception as error:
        # Never log exception messages or provider output: they may contain credentials,
        # database URLs, object keys, or personal data. Stage + class are sufficient
        # to locate the failing adapter without leaking those values.
        error_type = type(error).__name__[:80]
        # Expose only fixed, credential-free validation messages. Never log
        # arbitrary exception text, URLs, credentials, or provider output.
        safe_value_errors = {
            "BACKUP_AGE_RECIPIENT must contain an age public recipient": "missing_age_recipient",
            "BACKUP_DATABASE_NAMES must list one or more safe database names": "invalid_database_names",
            "BACKUP_DATABASE_NAMES cannot repeat a database": "duplicate_database_names",
            "A valid direct PostgreSQL URL is required": "invalid_postgresql_url",
            "A direct PostgreSQL URL with a host and database name is required": "invalid_postgresql_url",
            "A PostgreSQL URL password requires a username": "invalid_postgresql_credentials",
            "PostgreSQL URL fragments and query-string passwords are not accepted": "invalid_postgresql_url_parameters",
            "PostgreSQL URL query parameters cannot override the database name": "invalid_postgresql_url_parameters",
            "PostgreSQL connection fields cannot contain line breaks": "invalid_postgresql_connection_fields",
            "BACKUP_S3_URI must start with s3://": "invalid_backup_destination_scheme",
            "BACKUP_S3_URI is malformed": "malformed_backup_destination",
            "BACKUP_S3_URI must contain only a bucket and object prefix": "invalid_backup_destination",
            "BACKUP_S3_URI must identify a non-empty backup prefix": "missing_backup_prefix",
            "An age public recipient is required": "missing_age_recipient",
            "Database backup name must use letters, numbers, hyphens, or underscores": "invalid_database_name",
            "Backup retention and its bounds must be whole numbers": "invalid_retention_configuration",
            "Consumer retention bounds must remain within 2 to 3650 days": "invalid_retention_bounds",
        }
        message = str(error)
        safe_diagnostic = (
            message.split(": ", 1)[0] + ": " + safe_value_errors[message.split(": ", 1)[1]]
            if isinstance(error, ValueError)
            and message.startswith("DATABASE_BACKUP_URL_")
            and ": " in message
            and message.split(": ", 1)[1] in safe_value_errors
            else safe_value_errors.get(message, "unclassified_value_error")
            if isinstance(error, ValueError)
            else "unavailable"
        )
        _logger.error(
            "Backup job failed: job_id=%s stage=%s exception_type=%s diagnostic=%s",
            job_id, stage, error_type, safe_diagnostic,
        )
        finish_backup_job(job_id, artifact_keys=[], error_type=error_type)
        _notify_failure(job_id)


def _execute_production_restore(job_id: str, backup_id: str, retention_days: int) -> None:
    """Create a pre-restore backup, then preserve a fail-closed state around Supabase PITR."""
    mark_backup_job_running(job_id)
    restore_request_started = False
    try:
        policy = get_backup_policy()
        configure_backup_retention_tiers(
            daily_days=retention_days,
            weekly_days=int(policy["weekly_retention_days"]),
            monthly_days=int(policy["monthly_retention_days"]),
        )
        pre_restore_keys = run_configured_backups(retention_days=retention_days)
        for key in pre_restore_keys:
            if not verify_backup_object(key)["verified"]:
                raise RuntimeError("Pre-restore backup failed independent integrity verification")
        # Persist the uncertain-outcome state BEFORE the external request. If the
        # process dies or the request times out, automatic backups remain paused.
        mark_production_restore_reconciliation_required(job_id)
        restore_request_started = True
        restore_supabase_backup(backup_id)
        # Supabase PITR is asynchronous; acceptance is not evidence that recovery finished.
        pre_restore_job_id = create_backup_job("pre_restore", retention_days)
        mark_backup_job_running(pre_restore_job_id)
        finish_backup_job(pre_restore_job_id, artifact_keys=pre_restore_keys)
        finish_backup_job(job_id, artifact_keys=[], accepted=True)
    except Exception as error:
        if restore_request_started:
            # The provider may have accepted the request despite a timeout or process
            # interruption. Require explicit Head Admin reconciliation before resuming.
            mark_production_restore_reconciliation_required(job_id)
            _logger.error("Production restore outcome requires owner reconciliation: %s", type(error).__name__)
            return
        # The restoration request is never sent when the pre-restore backup fails.
        finish_backup_job(job_id, artifact_keys=[], error_type=type(error).__name__[:80])
        _notify_failure(job_id)


def _execute_staging_restore(job_id: str, key: str, database_name: str) -> None:
    """Run the existing empty-target guarded restore into one configured staging database."""
    mark_backup_job_running(job_id)
    try:
        restore_backup_to_staging(key, database_name)
        finish_backup_job(job_id, artifact_keys=[key])
    except Exception as error:
        finish_backup_job(job_id, artifact_keys=[], error_type=type(error).__name__[:80])
        _notify_failure(job_id)


def _notify_failure(job_id: str) -> bool:
    """Ask Secure Login to durably notify its Head Admin without exposing provider output."""
    job = get_backup_job(job_id)
    if not job or job["status"] != "failed" or job["failure_notification_sent"]:
        return False
    base_url = os.environ.get("DATABASE_BACKUP_SECURE_LOGIN_URL", "").strip().rstrip("/")
    token = os.environ.get("DATABASE_BACKUP_SECURE_LOGIN_API_TOKEN", "").strip()
    if urlsplit(base_url).scheme != "https" or not urlsplit(base_url).netloc or len(token) < 32:
        _logger.error("Owner backup failure notification is not configured")
        return False
    payload = json.dumps({
        "job_id": job_id, "operation": str(job["kind"])[:32],
        "error_type": str(job["error_type"] or "BackupOperationFailed")[:80],
    }).encode("utf-8")
    request = URLRequest(
        f"{base_url}/internal/v1/database-backup/failure", data=payload,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=10) as response:
            result = json.loads(response.read(4096))
        if result.get("stored") is not True:
            return False
    except (HTTPError, URLError, TimeoutError, ValueError, AttributeError):
        _logger.error("Secure Login did not confirm the backup failure notification")
        return False
    mark_failure_notification_sent(job_id)
    return True


def _next_scheduled_at(policy: dict[str, object], now: datetime | None = None) -> str | None:
    """Calculate the next UTC schedule from durable policy, not web-process uptime."""
    if not policy["enabled"]:
        return None
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    target = current.replace(hour=int(policy["schedule_hour_utc"]), minute=0, second=0, microsecond=0)
    if target <= current:
        target += timedelta(days=1)
    return target.isoformat()


def _has_unfinished_operation() -> bool:
    """Keep backup work stopped until an accepted production restore is verified."""
    return any(
        job["status"] in {"queued", "running"}
        or (job["kind"] == "production_restore" and job["status"] in {"accepted", "reconciliation_required"})
        for job in list_backup_jobs(200)
    )


def _retention_days_for_key(key: str, policy: dict[str, object]) -> int:
    """Present each artifact's configured expiration according to its S3 tier."""
    if "/weekly/" in key:
        return int(policy["weekly_retention_days"])
    if "/monthly/" in key:
        return int(policy["monthly_retention_days"])
    return int(policy["retention_days"])


@app.middleware("http")
async def control_api_abuse_limits(request: Request, call_next):
    """Bound body size and failed service credentials without logging request data."""
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > 16_384:
                return JSONResponse(
                    status_code=413, content={"detail": "Control request is too large"},
                )
        except ValueError:
            return JSONResponse(
                status_code=400, content={"detail": "Invalid content length"},
            )
    elif request.method in {"POST", "PUT", "PATCH"}:
        return JSONResponse(
            status_code=411, content={"detail": "Content length is required for control mutations"},
        )
    identity = request.client.host if request.client else "unknown"
    now = time.monotonic()
    attempts = [stamp for stamp in _recent_auth_failures.get(identity, []) if now - stamp < 60]
    if len(attempts) >= 10:
        return JSONResponse(
            status_code=429, content={"detail": "Too many failed service authentication attempts"},
        )
    response = await call_next(request)
    if response.status_code == 401:
        attempts.append(now)
        _recent_auth_failures[identity] = attempts
    elif response.status_code < 400:
        _recent_auth_failures.pop(identity, None)
    return response


def _scheduler_loop() -> None:
    """Run policy-driven daily backups in the dedicated backup service process."""
    global _scheduler_last_tick
    while True:
        _scheduler_last_tick = time.monotonic()
        try:
            for failed_job in list_pending_failure_notifications():
                _notify_failure(str(failed_job["id"]))
            policy = get_backup_policy()
            now = datetime.now(timezone.utc)
            if policy["enabled"] and now.hour >= int(policy["schedule_hour_utc"]):
                with _job_lock:
                    if not _has_unfinished_operation():
                        job_id = create_scheduled_job_for_today(int(policy["retention_days"]))
                        if job_id:
                            _execute_backup_job(job_id, int(policy["retention_days"]), scheduled=True)
        except Exception as error:
            # The job journal records operation failures; transient state-store errors retry on the next poll.
            _logger.error("Backup scheduler check failed: %s", type(error).__name__)
        time.sleep(30)


@app.get("/health", response_model=None)
def get_service_health() -> JSONResponse | dict[str, object]:
    """Expose non-sensitive process/scheduler readiness for an external uptime monitor."""
    try:
        policy = get_backup_policy()
        latest_success = get_latest_backup_job("last_success")
    except Exception:
        return JSONResponse(status_code=503, content={"status": "unavailable", "state_store": "unavailable"})
    scheduler_age = None if _scheduler_last_tick is None else time.monotonic() - _scheduler_last_tick
    operation_running = any(job["status"] in {"queued", "running"} for job in list_backup_jobs(200))
    scheduler_ready = scheduler_age is not None and (scheduler_age <= 90 or operation_running)
    status = "ok" if scheduler_ready else "degraded"
    return {
        "status": status,
        "state_store": "ok",
        "automatic_backups_enabled": bool(policy["enabled"]),
        "scheduler_last_tick_age_seconds": None if scheduler_age is None else int(scheduler_age),
        "operation_active": operation_running,
        "last_successful_backup_at": latest_success["completed_at"] if latest_success else None,
    } if scheduler_ready else JSONResponse(status_code=503, content={
        "status": status, "state_store": "ok", "scheduler_last_tick_age_seconds": int(scheduler_age or 0),
    })


@app.get("/internal/v1/secure-login/backups/status")
def get_backup_status(authorization: str | None = Header(default=None)) -> dict[str, object]:
    _require_service_token(authorization)
    policy = get_backup_policy()
    jobs = list_backup_jobs(20)
    latest_success = get_latest_backup_job("last_success")
    latest_restore = get_latest_backup_job("last_restore")
    latest_failure = get_latest_backup_job("last_failure")
    try:
        artifacts = list_backup_objects()
        storage_status = "ok"
    except Exception:
        artifacts = []
        storage_status = "unavailable"
    return {
        "policy": policy,
        "next_scheduled_at": _next_scheduled_at(policy),
        "last_success": latest_success,
        "last_failure": latest_failure,
        "last_restore_request": latest_restore,
        "backup_count": len(artifacts),
        "storage_status": storage_status,
        "encryption_status": "enabled" if (
            os.environ.get("BACKUP_AGE_RECIPIENT", "").strip()
            and os.path.isfile(os.environ.get("DATABASE_BACKUP_AGE_IDENTITY_FILE", ""))
        ) else "unavailable",
        "failure_notifications_configured": bool(
            os.environ.get("DATABASE_BACKUP_SECURE_LOGIN_URL", "").strip()
            and len(os.environ.get("DATABASE_BACKUP_SECURE_LOGIN_API_TOKEN", "").strip()) >= 32
        ),
    }


@app.get("/internal/v1/secure-login/backups")
def get_backup_history(authorization: str | None = Header(default=None)) -> dict[str, object]:
    _require_service_token(authorization)
    try:
        artifacts = list_backup_objects()
    except Exception as error:
        raise HTTPException(status_code=503, detail="Backup storage is unavailable") from error
    jobs = list_backup_jobs(100)
    policy = get_backup_policy()
    latest_by_key = {
        key: job for job in jobs for key in (job.get("artifact_keys") or [])
    }
    for artifact in artifacts:
        job = latest_by_key.get(artifact["key"])
        artifact["status"] = "verified" if job and job["status"] == "succeeded" else "unverified"
        artifact["job"] = job
        artifact["retention_days"] = _retention_days_for_key(str(artifact["key"]), policy)
    try:
        supabase = list_supabase_backups()
    except SupabaseBackupUnavailable:
        supabase = {"backups": [], "pitr_enabled": False, "provider_status": "unavailable"}
    else:
        supabase["provider_status"] = "ok"
    return {"backups": sorted(artifacts, key=lambda item: str(item["last_modified"]), reverse=True),
            "jobs": jobs, "supabase": supabase}


@app.post("/internal/v1/secure-login/backups", status_code=202)
def create_manual_backup(
    background_tasks: BackgroundTasks,
    authorization: str | None = Header(default=None),
) -> dict[str, object]:
    _require_service_token(authorization)
    with _job_lock:
        if _has_unfinished_operation():
            raise HTTPException(status_code=409, detail="A backup operation is already running")
        policy = get_backup_policy()
        job_id = create_backup_job("manual", int(policy["retention_days"]))
    background_tasks.add_task(_execute_backup_job, job_id, int(policy["retention_days"]))
    return {"job_id": job_id, "status": "queued"}


@app.put("/internal/v1/secure-login/backups/policy")
def save_backup_policy(
    payload: BackupPolicyRequest,
    authorization: str | None = Header(default=None),
) -> dict[str, object]:
    _require_service_token(authorization)
    if payload.weekly_retention_days < payload.retention_days or payload.monthly_retention_days < payload.weekly_retention_days:
        raise HTTPException(status_code=422, detail="Retention tiers must increase from daily to weekly to monthly")
    try:
        configure_backup_retention_tiers(
            daily_days=payload.retention_days,
            weekly_days=payload.weekly_retention_days,
            monthly_days=payload.monthly_retention_days,
        )
        return update_backup_policy(
            enabled=payload.enabled, schedule_hour_utc=payload.schedule_hour_utc,
            retention_days=payload.retention_days,
            weekly_retention_days=payload.weekly_retention_days,
            monthly_retention_days=payload.monthly_retention_days,
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail="Backup policy is outside supported bounds") from error
    except Exception as error:
        raise HTTPException(status_code=503, detail="Backup retention could not be verified or applied") from error


@app.post("/internal/v1/secure-login/backups/verify")
def verify_backup(
    payload: VerifyBackupRequest,
    authorization: str | None = Header(default=None),
) -> dict[str, object]:
    _require_service_token(authorization)
    try:
        result = verify_backup_object(payload.key)
    except (ValueError, RuntimeError, subprocess.SubprocessError):
        raise HTTPException(status_code=503, detail="Backup verification failed") from None
    return result


@app.post("/internal/v1/secure-login/backups/download")
def create_backup_download(
    payload: DownloadBackupRequest,
    authorization: str | None = Header(default=None),
) -> dict[str, object]:
    _require_service_token(authorization)
    try:
        return create_encrypted_backup_download_url(payload.key)
    except ValueError as error:
        raise HTTPException(status_code=404, detail="Encrypted backup not found") from error
    except subprocess.SubprocessError as error:
        raise HTTPException(status_code=503, detail="Encrypted backup download is unavailable") from error


@app.post("/internal/v1/secure-login/backups/restore-production", status_code=202)
def request_production_restore(
    payload: ProductionRestoreRequest,
    background_tasks: BackgroundTasks,
    authorization: str | None = Header(default=None),
) -> dict[str, object]:
    """Queue native Supabase PITR only after exact confirmation and pre-backup setup."""
    _require_service_token(authorization)
    if payload.confirmation != "RESTORE SECURE LOGIN PRODUCTION":
        raise HTTPException(status_code=422, detail="Production restore confirmation did not match")
    try:
        catalog = list_supabase_backups()
    except SupabaseBackupUnavailable as error:
        raise HTTPException(status_code=503, detail="Supabase backup management is unavailable") from error
    if not catalog["pitr_enabled"]:
        raise HTTPException(status_code=409, detail="Supabase Point-in-Time Recovery is not enabled")
    selected = next((item for item in catalog["backups"] if item["id"] == payload.backup_id), None)
    if not selected or str(selected["status"]).upper() != "COMPLETED":
        raise HTTPException(status_code=404, detail="The selected completed Supabase backup was not found")
    with _job_lock:
        if _has_unfinished_operation():
            raise HTTPException(status_code=409, detail="A backup operation is already running")
        policy = get_backup_policy()
        job_id = create_backup_job("production_restore", int(policy["retention_days"]))
    background_tasks.add_task(
        _execute_production_restore, job_id, payload.backup_id, int(policy["retention_days"]),
    )
    return {"job_id": job_id, "status": "queued", "message": "Pre-restore backup will complete before Supabase PITR is requested."}


@app.post("/internal/v1/secure-login/backups/restore-production/{job_id}/confirm-complete")
def confirm_production_restore_completion(
    job_id: str, authorization: str | None = Header(default=None),
) -> dict[str, object]:
    """Resume backups only after Secure Login's Head Admin verifies provider and app health."""
    _require_service_token(authorization)
    if len(job_id) > 36:
        raise HTTPException(status_code=404, detail="Production restore job not found")
    if not confirm_production_restore(job_id):
        raise HTTPException(status_code=409, detail="Restore job is not awaiting completion confirmation")
    return {"job_id": job_id, "status": "succeeded", "owner_confirmed_health_check": True}


@app.post("/internal/v1/secure-login/backups/restore-staging", status_code=202)
def request_staging_restore(
    payload: StagingRestoreRequest,
    background_tasks: BackgroundTasks,
    authorization: str | None = Header(default=None),
) -> dict[str, object]:
    """Queue a restore only into a configured empty disposable staging target."""
    _require_service_token(authorization)
    if payload.confirmation != "RESTORE TO STAGING":
        raise HTTPException(status_code=422, detail="Staging restore confirmation did not match")
    with _job_lock:
        if _has_unfinished_operation():
            raise HTTPException(status_code=409, detail="A backup or restore operation is already running")
        job_id = create_backup_job("staging_restore", int(get_backup_policy()["retention_days"]))
    background_tasks.add_task(_execute_staging_restore, job_id, payload.key, payload.database_name)
    return {"job_id": job_id, "status": "queued", "message": "The selected archive will be restored to the configured empty staging database."}
