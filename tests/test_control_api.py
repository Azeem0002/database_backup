from __future__ import annotations

from datetime import datetime, timezone
import json
import hashlib
from pathlib import Path
from types import SimpleNamespace
import time

import pytest

from database_backup.adapters import control_store
from database_backup.api import _next_scheduled_at, _require_service_token
from fastapi import HTTPException
from fastapi import BackgroundTasks

from database_backup import api
from database_backup.adapters import backup_catalog


def test_control_store_defaults_to_enabled_daily_policy_and_updates_atomically(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_BACKUP_STATE_PATH", str(tmp_path / "state.sqlite3"))
    control_store.initialize_control_store()
    assert control_store.get_backup_policy() == {
        "enabled": True, "schedule_hour_utc": 3, "retention_days": 14,
        "weekly_retention_days": 56, "monthly_retention_days": 365,
        "updated_at": control_store.get_backup_policy()["updated_at"],
    }

    saved = control_store.update_backup_policy(enabled=False, schedule_hour_utc=8, retention_days=30)
    assert saved["enabled"] is False
    assert saved["schedule_hour_utc"] == 8
    assert saved["retention_days"] == 30


@pytest.mark.parametrize("hour,retention", [(-1, 14), (24, 14), (3, 1), (3, 3651)])
def test_control_store_rejects_unsafe_policy_values(monkeypatch, tmp_path, hour, retention):
    monkeypatch.setenv("DATABASE_BACKUP_STATE_PATH", str(tmp_path / "state.sqlite3"))
    control_store.initialize_control_store()
    with pytest.raises(ValueError):
        control_store.update_backup_policy(enabled=True, schedule_hour_utc=hour, retention_days=retention)


def test_control_store_requires_ordered_retention_tiers(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_BACKUP_STATE_PATH", str(tmp_path / "state.sqlite3"))
    control_store.initialize_control_store()
    with pytest.raises(ValueError):
        control_store.update_backup_policy(
            enabled=True, schedule_hour_utc=3, retention_days=14,
            weekly_retention_days=13, monthly_retention_days=365,
        )


def test_control_store_persists_only_safe_job_metadata(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_BACKUP_STATE_PATH", str(tmp_path / "state.sqlite3"))
    control_store.initialize_control_store()
    job_id = control_store.create_backup_job("manual", 14)
    control_store.mark_backup_job_running(job_id)
    control_store.finish_backup_job(job_id, artifact_keys=["s3://private/backups/secure-login-1.dump.age"])
    job = control_store.list_backup_jobs()[0]
    assert job["id"] == job_id
    assert job["status"] == "succeeded"
    assert job["artifact_keys"] == ["s3://private/backups/secure-login-1.dump.age"]
    assert "DATABASE_BACKUP_URL" not in repr(job)


def test_control_store_marks_interrupted_operation_failed_on_restart(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_BACKUP_STATE_PATH", str(tmp_path / "state.sqlite3"))
    control_store.initialize_control_store()
    job_id = control_store.create_backup_job("manual", 14)
    control_store.mark_backup_job_running(job_id)
    control_store.initialize_control_store()
    assert control_store.list_backup_jobs()[0]["status"] == "failed"
    assert control_store.list_backup_jobs()[0]["error_type"] == "process_interrupted"


def test_accepted_restore_blocks_backup_until_owner_confirms_completion(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_BACKUP_STATE_PATH", str(tmp_path / "state.sqlite3"))
    control_store.initialize_control_store()
    job_id = control_store.create_backup_job("production_restore", 14)
    control_store.finish_backup_job(job_id, artifact_keys=[], accepted=True)
    assert api._has_unfinished_operation() is True
    assert control_store.confirm_production_restore(job_id) is True
    assert control_store.confirm_production_restore(job_id) is False
    assert api._has_unfinished_operation() is False


def test_failed_job_notification_is_durable_and_safe_to_retry(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_BACKUP_STATE_PATH", str(tmp_path / "state.sqlite3"))
    monkeypatch.setenv("DATABASE_BACKUP_SECURE_LOGIN_URL", "https://secure.example.test")
    monkeypatch.setenv("DATABASE_BACKUP_SECURE_LOGIN_API_TOKEN", "s" * 48)
    control_store.initialize_control_store()
    job_id = control_store.create_backup_job("scheduled:2026-12-29", 14)
    control_store.finish_backup_job(job_id, artifact_keys=[], error_type="CalledProcessError")

    class Response:
        def __enter__(self): return self
        def __exit__(self, *_): return None
        def read(self, _): return b'{"stored": true}'

    requests = []
    monkeypatch.setattr(api, "urlopen", lambda request, timeout: (requests.append(request) or Response()))
    assert api._notify_failure(job_id) is True
    assert api._notify_failure(job_id) is False
    assert len(requests) == 1
    assert control_store.list_backup_jobs()[0]["failure_notification_sent"] is True



def test_failed_backup_logs_safe_stage_and_exception_class(monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("DATABASE_BACKUP_STATE_PATH", str(tmp_path / "state.sqlite3"))
    control_store.initialize_control_store()
    job_id = control_store.create_backup_job("manual", 14)

    def fail_retention(**_):
        raise ValueError("sensitive provider detail must not be logged")

    monkeypatch.setattr(api, "configure_backup_retention_tiers", fail_retention)
    api._execute_backup_job(job_id, 14)

    job = control_store.get_backup_job(job_id)
    assert job["status"] == "failed"
    assert job["error_type"] == "ValueError"
    assert "stage=configure_retention_tiers" in caplog.text
    assert "exception_type=ValueError" in caplog.text
    assert "sensitive provider detail" not in caplog.text

def test_end_to_end_manual_backup_runs_independent_archive_check_and_surfaces_success(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_BACKUP_STATE_PATH", str(tmp_path / "state.sqlite3"))
    monkeypatch.setenv("DATABASE_BACKUP_SECURE_LOGIN_API_TOKEN", "s" * 48)
    monkeypatch.setenv("BACKUP_S3_URI", "s3://bucket/secure-login")
    control_store.initialize_control_store()
    key = "s3://bucket/secure-login/daily/login-20261229T030000000000Z-1.dump.age"
    monkeypatch.setattr(api, "configure_backup_retention_tiers", lambda **_: None)
    monkeypatch.setattr(api, "run_configured_backups", lambda **_: [key])
    verification_calls = []
    monkeypatch.setattr(api, "verify_backup_object", lambda artifact: (
        verification_calls.append(artifact) or {"verified": True, "archive_valid": True}
    ))
    monkeypatch.setattr(api, "list_backup_objects", lambda: [{
        "key": key, "size_bytes": 1234, "last_modified": "2026-12-29T03:00:00Z",
    }])

    background = BackgroundTasks()
    queued = api.create_manual_backup(background, "Bearer " + "s" * 48)
    assert queued["status"] == "queued"
    background.tasks[0].func(*background.tasks[0].args, **background.tasks[0].kwargs)
    status = api.get_backup_status("Bearer " + "s" * 48)
    history = api.get_backup_history("Bearer " + "s" * 48)

    assert status["last_success"]["id"] == queued["job_id"]
    assert history["backups"][0]["status"] == "verified"
    assert verification_calls == [key]


def test_end_to_end_staging_restore_uses_selected_artifact_and_finishes_job(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_BACKUP_STATE_PATH", str(tmp_path / "state.sqlite3"))
    monkeypatch.setenv("DATABASE_BACKUP_SECURE_LOGIN_API_TOKEN", "s" * 48)
    control_store.initialize_control_store()
    restored = []
    monkeypatch.setattr(api, "restore_backup_to_staging", lambda key, name: restored.append((key, name)))
    key = "s3://bucket/secure-login/daily/secure-login-20261229T030000000000Z-1.dump.age"
    background = BackgroundTasks()
    queued = api.request_staging_restore(
        api.StagingRestoreRequest(key=key, database_name="secure-login", confirmation="RESTORE TO STAGING"),
        background, "Bearer " + "s" * 48,
    )
    background.tasks[0].func(*background.tasks[0].args, **background.tasks[0].kwargs)
    job = control_store.list_backup_jobs()[0]
    assert queued["status"] == "queued"
    assert job["status"] == "succeeded"
    assert job["kind"] == "staging_restore"
    assert restored == [(key, "secure-login")]


def test_end_to_end_production_restore_requires_confirm_and_preserves_pre_restore_backup(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_BACKUP_STATE_PATH", str(tmp_path / "state.sqlite3"))
    monkeypatch.setenv("DATABASE_BACKUP_SECURE_LOGIN_API_TOKEN", "s" * 48)
    monkeypatch.setenv("BACKUP_S3_URI", "s3://bucket/secure-login")
    control_store.initialize_control_store()
    key = "s3://bucket/secure-login/daily/secure-login-20261229T030000000000Z-1.dump.age"
    restored = []
    monkeypatch.setattr(api, "list_supabase_backups", lambda: {
        "pitr_enabled": True, "backups": [{"id": "123", "status": "COMPLETED"}],
    })
    monkeypatch.setattr(api, "configure_backup_retention_tiers", lambda **_: None)
    monkeypatch.setattr(api, "run_configured_backups", lambda **_: [key])
    monkeypatch.setattr(api, "verify_backup_object", lambda _: {"verified": True, "archive_valid": True})
    monkeypatch.setattr(api, "restore_supabase_backup", lambda backup_id: restored.append(backup_id))
    monkeypatch.setattr(api, "list_backup_objects", lambda: [{
        "key": key, "size_bytes": 1234, "last_modified": "2026-12-29T03:00:00Z",
    }])

    denied = BackgroundTasks()
    with pytest.raises(HTTPException) as wrong_confirmation:
        api.request_production_restore(
            api.ProductionRestoreRequest(backup_id="123", confirmation="yes"),
            denied, "Bearer " + "s" * 48,
        )
    assert wrong_confirmation.value.status_code == 422

    background = BackgroundTasks()
    queued = api.request_production_restore(
        api.ProductionRestoreRequest(
            backup_id="123", confirmation="RESTORE SECURE LOGIN PRODUCTION",
        ),
        background, "Bearer " + "s" * 48,
    )
    background.tasks[0].func(*background.tasks[0].args, **background.tasks[0].kwargs)
    status = api.get_backup_status("Bearer " + "s" * 48)
    history = api.get_backup_history("Bearer " + "s" * 48)

    assert queued["status"] == "queued"
    assert restored == ["123"]
    assert status["last_restore_request"]["status"] == "accepted"
    assert status["last_success"]["kind"] == "pre_restore"
    assert api._has_unfinished_operation() is True
    assert any(item["status"] == "verified" for item in history["backups"])


def test_backup_catalog_follows_bounded_s3_pagination(monkeypatch):
    calls = []
    payloads = iter([
        {"Contents": [{"Key": "secure-login/one.dump.age", "Size": 10, "LastModified": "2026-01-01"}],
         "NextContinuationToken": "next-page"},
        {"Contents": [{"Key": "secure-login/two.dump.age", "Size": 20, "LastModified": "2026-01-02"}]},
    ])
    monkeypatch.setenv("BACKUP_S3_URI", "s3://bucket/secure-login")
    monkeypatch.setattr(backup_catalog, "_run_aws", lambda *args: (
        calls.append(args) or SimpleNamespace(stdout=json.dumps(next(payloads)))
    ))
    objects = backup_catalog.list_backup_objects()
    assert [item["size_bytes"] for item in objects] == [10, 20]
    assert "--continuation-token" in calls[1]
    assert calls[1][-1] == "next-page"


def test_scheduled_backup_tiers_use_stable_week_and_month_keys(monkeypatch):
    monkeypatch.setenv("BACKUP_S3_URI", "s3://bucket/secure-login")
    commands = []
    monkeypatch.setattr(backup_catalog.subprocess, "run", lambda command, **kwargs: (
        commands.append(command) or SimpleNamespace(stdout="")
    ))
    keys = backup_catalog.preserve_scheduled_backup_tiers(
        ["s3://bucket/secure-login/daily/secure-login-20261229T030000000000Z-1.dump.age"],
        now=datetime(2026, 12, 29, 3, tzinfo=timezone.utc),
    )
    assert keys == [
        "s3://bucket/secure-login/weekly/2026-W53/secure-login.dump.age",
        "s3://bucket/secure-login/monthly/2026-12/secure-login.dump.age",
    ]
    assert len(commands) == 2
    assert all("--only-show-errors" in command for command in commands)


def test_health_marks_a_stale_scheduler_degraded(monkeypatch):
    monkeypatch.setattr(api, "get_backup_policy", lambda: {"enabled": True})
    monkeypatch.setattr(api, "get_latest_backup_job", lambda _: None)
    monkeypatch.setattr(api, "list_backup_jobs", lambda _: [])
    monkeypatch.setattr(api, "_scheduler_last_tick", time.monotonic() - 91)
    result = api.get_service_health()
    assert result.status_code == 503


def test_remote_backup_verification_hashes_download_decrypts_and_parses(monkeypatch, tmp_path):
    ciphertext = b"age ciphertext fixture"
    identity = tmp_path / "identity.txt"
    identity.write_text("fixture identity", encoding="utf-8")
    monkeypatch.setenv("BACKUP_S3_URI", "s3://bucket/secure-login")
    monkeypatch.setenv("DATABASE_BACKUP_AGE_IDENTITY_FILE", str(identity))

    def run(command, **kwargs):
        if "head-object" in command:
            return SimpleNamespace(stdout=json.dumps({
                "ContentLength": len(ciphertext),
                "Metadata": {"sha256": hashlib.sha256(ciphertext).hexdigest()},
            }))
        if "s3" in command and "cp" in command:
            Path(command[-2]).write_bytes(ciphertext)
            return SimpleNamespace(stdout="")
        if command[0] == "age":
            Path(command[command.index("--output") + 1]).write_bytes(b"postgres archive")
            return SimpleNamespace(stdout="")
        assert command[:2] == ["pg_restore", "--list"]
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(backup_catalog.subprocess, "run", run)
    result = backup_catalog.verify_backup_object("s3://bucket/secure-login/daily/login-20261229T030000000000Z-1.dump.age")
    assert result["verified"] is True
    assert result["archive_valid"] is True


def test_service_authentication_fails_closed_and_compares_dedicated_token(monkeypatch):
    monkeypatch.setenv("DATABASE_BACKUP_SECURE_LOGIN_API_TOKEN", "s" * 48)
    _require_service_token("Bearer " + "s" * 48)
    with pytest.raises(HTTPException) as rejected:
        _require_service_token("Bearer wrong")
    assert rejected.value.status_code == 401
    monkeypatch.setenv("DATABASE_BACKUP_SECURE_LOGIN_API_TOKEN", "short")
    with pytest.raises(HTTPException) as unavailable:
        _require_service_token("Bearer short")
    assert unavailable.value.status_code == 503


def test_next_schedule_is_utc_and_disabled_policy_has_no_next_run():
    now = datetime(2026, 12, 29, 2, 30, tzinfo=timezone.utc)
    assert _next_scheduled_at({"enabled": True, "schedule_hour_utc": 3}, now) == "2026-12-29T03:00:00+00:00"
    assert _next_scheduled_at({"enabled": True, "schedule_hour_utc": 3}, now.replace(hour=4)) == "2026-12-30T03:00:00+00:00"
    assert _next_scheduled_at({"enabled": False, "schedule_hour_utc": 3}, now) is None


def test_http_control_status_requires_service_auth_and_exposes_no_credentials(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_BACKUP_STATE_PATH", str(tmp_path / "state.sqlite3"))
    monkeypatch.setenv("DATABASE_BACKUP_SECURE_LOGIN_API_TOKEN", "s" * 48)
    monkeypatch.setattr(api, "list_backup_objects", lambda: [])
    control_store.initialize_control_store()
    control_store.update_backup_policy(enabled=False, schedule_hour_utc=3, retention_days=14)

    allowed = api.get_backup_status("Bearer " + "s" * 48)
    assert allowed["policy"]["enabled"] is False
    assert allowed["backup_count"] == 0
    assert "DATABASE_BACKUP_URL" not in repr(allowed)
    assert "AWS_SECRET_ACCESS_KEY" not in repr(allowed)
