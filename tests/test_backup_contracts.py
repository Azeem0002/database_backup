from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from database_backup.application import backup_databases
from database_backup.application.backup_databases import configured_database_names
from database_backup.adapters.backup_service import backup_postgresql_database
from database_backup.adapters.s3_retention import (
    BackupConfigurationError,
    configure_backup_lifecycle,
    configured_retention_days,
    lifecycle_rule,
    merge_lifecycle_rule,
    parse_s3_prefix,
)


def test_s3_prefix_and_versioned_retention_rule():
    assert parse_s3_prefix("s3://private-bucket/app/data/") == ("private-bucket", "app/data/")
    assert lifecycle_rule("app/data/", 90, "test") == {
        "ID": "test", "Status": "Enabled", "Filter": {"Prefix": "app/data/"},
        "Expiration": {"Days": 89}, "NoncurrentVersionExpiration": {"NoncurrentDays": 1},
    }
    with pytest.raises(ValueError):
        parse_s3_prefix("s3://private-bucket")


def test_lifecycle_update_preserves_other_bucket_rules():
    old = {"Rules": [{"ID": "keep", "Status": "Enabled"}, {"ID": "replace", "Status": "Disabled"}]}
    rule = {"ID": "replace", "Status": "Enabled"}
    assert merge_lifecycle_rule(old, rule) == {"Rules": [{"ID": "keep", "Status": "Enabled"}, rule]}


def test_lifecycle_configuration_fails_closed_and_applies_scoped_rule(monkeypatch):
    monkeypatch.setenv("DATABASE_BACKUP_URL_SECRET", "postgresql://private:secret@db/registry")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-only-secret")
    lifecycle = {"Rules": [{"ID": "unrelated", "Status": "Enabled"}]}

    def run(args, **kwargs):
        assert "DATABASE_BACKUP_URL_SECRET" not in kwargs["env"]
        assert kwargs["env"]["AWS_SECRET_ACCESS_KEY"] == "aws-only-secret"
        if "get-bucket-versioning" in args:
            return subprocess.CompletedProcess(args, 0, '{"Status":"Enabled"}', "")
        if "get-object-lock-configuration" in args:
            return subprocess.CompletedProcess(args, 0, "{}", "")
        if "get-bucket-lifecycle-configuration" in args:
            return subprocess.CompletedProcess(args, 0, json.dumps(lifecycle), "")
        if "put-bucket-lifecycle-configuration" in args:
            lifecycle.update(json.loads(args[args.index("--lifecycle-configuration") + 1]))
            return subprocess.CompletedProcess(args, 0, "", "")
        raise AssertionError(args)

    configure_backup_lifecycle("s3://bucket/product/backups", 90, run=run)
    assert any(rule["ID"] == "unrelated" for rule in lifecycle["Rules"])
    assert any(rule["ID"] == "database-backup-retention" for rule in lifecycle["Rules"])

    def versioning_disabled(args, **kwargs):
        if "get-bucket-versioning" in args:
            return subprocess.CompletedProcess(args, 0, '{"Status":"Suspended"}', "")
        raise AssertionError(args)

    with pytest.raises(BackupConfigurationError, match="versioning must be enabled"):
        configure_backup_lifecycle("s3://bucket/product/backups", 90, run=versioning_disabled)

    put_calls = []

    def unreadable_lifecycle(args, **kwargs):
        if "get-bucket-versioning" in args:
            return subprocess.CompletedProcess(args, 0, '{"Status":"Enabled"}', "")
        if "get-object-lock-configuration" in args:
            return subprocess.CompletedProcess(args, 1, "", "NoSuchObjectLockConfiguration")
        if "get-bucket-lifecycle-configuration" in args:
            return subprocess.CompletedProcess(args, 1, "", "AccessDenied")
        put_calls.append(args)
        raise AssertionError("Must not overwrite unreadable lifecycle state")

    with pytest.raises(BackupConfigurationError, match="Unable to read bucket lifecycle"):
        configure_backup_lifecycle("s3://bucket/product/backups", 90, run=unreadable_lifecycle)
    assert put_calls == []


def test_external_lifecycle_mode_skips_bucket_management_calls(monkeypatch):
    monkeypatch.setenv("BACKUP_LIFECYCLE_MODE", "external")

    def unexpected_call(*args, **kwargs):
        raise AssertionError("External lifecycle mode must not call bucket-management APIs")

    configure_backup_lifecycle(
        "s3://bucket/secure-login", 90, run=unexpected_call
    )


def test_lifecycle_mode_rejects_unknown_values(monkeypatch):
    monkeypatch.setenv("BACKUP_LIFECYCLE_MODE", "disabled")
    with pytest.raises(BackupConfigurationError, match="BACKUP_LIFECYCLE_MODE"):
        configure_backup_lifecycle(
            "s3://bucket/secure-login", 90,
            run=lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError(args)),
        )


def test_backup_upload_dumps_encrypts_uploads_and_verifies_ciphertext(monkeypatch):
    commands = []
    pgpass = []
    encrypted_bytes = b"encrypted dump"

    def run(args, **kwargs):
        commands.append((args, kwargs))
        if args[0] == "pg_dump":
            assert "secret" not in args[-1]
            assert "DATABASE_BACKUP_URL_OTHER" not in kwargs["env"]
            assert "AWS_SECRET_ACCESS_KEY" not in kwargs["env"]
            pass_path = Path(kwargs["env"]["PGPASSFILE"])
            assert "PGPASSWORD" not in kwargs["env"]
            pgpass.append((pass_path.read_text(encoding="utf-8"), pass_path.stat().st_mode & 0o777))
            Path(args[args.index("--file") + 1]).write_bytes(b"database dump")
        elif args[0] == "age":
            assert "DATABASE_BACKUP_URL_OTHER" not in kwargs["env"]
            assert "AWS_SECRET_ACCESS_KEY" not in kwargs["env"]
            Path(args[args.index("--output") + 1]).write_bytes(encrypted_bytes)
        elif "s3" in args and "cp" in args:
            assert "DATABASE_BACKUP_URL_OTHER" not in kwargs["env"]
            assert kwargs["env"]["AWS_SECRET_ACCESS_KEY"] == "test-aws-secret"
            assert Path(args[args.index("cp") + 1]).read_bytes() == encrypted_bytes
            metadata = args[args.index("--metadata") + 1]
            assert metadata == f"sha256={hashlib.sha256(encrypted_bytes).hexdigest()}"
        elif "s3api" in args and "head-object" in args:
            assert args[args.index("--bucket") + 1] == "bucket"
            assert args[args.index("--key") + 1].startswith("app/registry-")
            return subprocess.CompletedProcess(
                args, 0,
                json.dumps({
                    "ContentLength": len(encrypted_bytes),
                    "Metadata": {"sha256": hashlib.sha256(encrypted_bytes).hexdigest()},
                }),
                "",
            )
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setenv("PGPASSWORD", "inherited-secret")
    monkeypatch.setenv("DATABASE_BACKUP_URL_OTHER", "postgresql://other:secret@db/other")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test-aws-secret")
    key = backup_postgresql_database(
        "registry", "postgresql://backup:secret@db.example.test:5432/registry?sslmode=require", "s3://bucket/app", "age1recipient",
        endpoint_url="https://s3.example.test",
        now=datetime(2026, 1, 2, tzinfo=timezone.utc), run=run,
    )
    assert key.startswith("s3://bucket/app/registry-20260102T000000000000Z-")
    assert [command[0][0] for command in commands] == ["pg_dump", "age", "aws", "aws"]
    assert commands[-2][0][1:3] == ["--endpoint-url", "https://s3.example.test"]
    assert commands[-1][0][1:3] == ["--endpoint-url", "https://s3.example.test"]
    assert pgpass[0][0] == "db.example.test:5432:registry:backup:secret\n"
    assert pgpass[0][1] == 0o600


@pytest.mark.parametrize(
    "remote",
    [
        {"ContentLength": 99, "Metadata": {"sha256": "wrong"}},
        {"ContentLength": 14, "Metadata": {"sha256": "wrong"}},
        {"ContentLength": 14, "Metadata": {}},
        {"ContentLength": 14},
        {},
    ],
)
def test_backup_fails_when_uploaded_artifact_integrity_cannot_be_verified(monkeypatch, remote):
    from database_backup.adapters.backup_service import BackupIntegrityError

    def run(args, **kwargs):
        if args[0] == "pg_dump":
            Path(args[args.index("--file") + 1]).write_bytes(b"dump")
        elif args[0] == "age":
            Path(args[args.index("--output") + 1]).write_bytes(b"encrypted dump")
        elif "s3api" in args:
            return subprocess.CompletedProcess(args, 0, json.dumps(remote), "")
        return subprocess.CompletedProcess(args, 0, "", "")

    with pytest.raises(BackupIntegrityError):
        backup_postgresql_database(
            "registry", "postgresql://backup@db.example.test:5432/registry",
            "s3://bucket/backups", "age1recipient", run=run,
        )


def test_backup_fails_when_uploaded_object_metadata_is_unreadable():
    from database_backup.adapters.backup_service import BackupIntegrityError

    def run(args, **kwargs):
        if args[0] == "pg_dump":
            Path(args[args.index("--file") + 1]).write_bytes(b"dump")
        elif args[0] == "age":
            Path(args[args.index("--output") + 1]).write_bytes(b"encrypted")
        elif "s3api" in args:
            return subprocess.CompletedProcess(args, 0, "not-json", "")
        return subprocess.CompletedProcess(args, 0, "", "")

    with pytest.raises(BackupIntegrityError, match="metadata could not be verified"):
        backup_postgresql_database(
            "registry", "postgresql://backup@db.example.test:5432/registry",
            "s3://bucket/backups", "age1recipient", run=run,
        )


def test_database_name_list_is_validated_and_unique():
    assert configured_database_names("registry, secure-login") == ["registry", "secure-login"]
    with pytest.raises(ValueError):
        configured_database_names("registry,registry")
    with pytest.raises(ValueError):
        configured_database_names("../outside")


def test_consumer_can_bound_retention_without_changing_shared_default(monkeypatch):
    monkeypatch.setenv("BACKUP_RETENTION_MIN_DAYS", "30")
    monkeypatch.setenv("BACKUP_RETENTION_MAX_DAYS", "90")
    assert configured_retention_days("90") == 90
    with pytest.raises(ValueError, match="between 30 and 90"):
        configured_retention_days("29")


def test_backup_rejects_non_postgresql_urls_before_running_commands():
    """Only direct PostgreSQL URLs may reach pg_dump."""
    commands = []
    for url in (
        "sqlite:///tmp/registry.db",
        "postgresql://backup@db/registry?password=secret",
        "postgresql://backup@db/registry#secret",
    ):
        with pytest.raises(ValueError, match="PostgreSQL URL"):
            backup_postgresql_database(
                "registry", url, "s3://bucket/backups", "age1recipient",
                run=lambda args, **kwargs: commands.append(args),
            )
    assert commands == []


def test_backup_runner_validates_every_database_url_before_retention_changes(monkeypatch):
    """Bad deployment URLs fail before lifecycle commands or any database dump."""
    monkeypatch.setenv("BACKUP_S3_URI", "s3://bucket/backups")
    monkeypatch.setenv("BACKUP_AGE_RECIPIENT", "age1recipient")
    monkeypatch.setenv("BACKUP_DATABASE_NAMES", "first,second")
    monkeypatch.setenv("DATABASE_BACKUP_URL_FIRST", "postgresql://backup@db/first")
    monkeypatch.setenv("DATABASE_BACKUP_URL_SECOND", "sqlite:///tmp/second.db")
    lifecycle_calls = []
    monkeypatch.setattr(backup_databases, "configure_backup_lifecycle", lambda *args, **kwargs: lifecycle_calls.append(args))

    with pytest.raises(ValueError, match="DATABASE_BACKUP_URL_SECOND"):
        backup_databases.run_configured_backups()
    assert lifecycle_calls == []


def test_s3_prefix_rejects_query_credentials_and_malformed_bucket_target():
    """Retention and upload reject ambiguous object-store URIs."""
    for uri in (
        "s3://user@bucket/backups", "s3://bucket:9000/backups",
        "s3://bucket/backups?version=1", "s3://bucket/backups#fragment",
    ):
        with pytest.raises(ValueError):
            parse_s3_prefix(uri)


def test_lifecycle_rejects_malformed_object_lock_json_shape():
    """Unverifiable Object Lock responses fail closed with a domain error."""
    def malformed_lock(args, **kwargs):
        if "get-bucket-versioning" in args:
            return subprocess.CompletedProcess(args, 0, '{"Status":"Enabled"}', "")
        if "get-object-lock-configuration" in args:
            return subprocess.CompletedProcess(args, 0, '["unexpected"]', "")
        raise AssertionError(args)

    with pytest.raises(BackupConfigurationError, match="Object Lock configuration"):
        configure_backup_lifecycle("s3://bucket/backups", 90, run=malformed_lock)


def test_backup_rejects_pgpass_line_injection_before_external_commands():
    commands = []
    with pytest.raises(ValueError, match="connection fields cannot contain line breaks"):
        backup_postgresql_database(
            "registry",
            "postgresql://backup%0Ainjected:secret@db.example.test:5432/registry",
            "s3://bucket/backups",
            "age1recipient",
            run=lambda args, **kwargs: commands.append(args),
        )
    assert commands == []
