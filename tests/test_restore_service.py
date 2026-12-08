from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from database_backup.adapters.restore_service import restore_encrypted_backup


def test_restore_uses_private_pgpassfile_and_password_free_command(monkeypatch):
    commands = []

    def run(args, **kwargs):
        commands.append((args, kwargs))
        if args[0] == "psql":
            assert "secret" not in args[args.index("--dbname") + 1]
            assert "RESTORE_CHECK_DATABASE_URL" not in kwargs["env"]
            assert "PGPASSWORD" not in kwargs["env"]
            assert "DATABASE_BACKUP_URL_OTHER" not in kwargs["env"]
            assert "SELECT CASE" in args[args.index("--command") + 1]
            return subprocess.CompletedProcess(args, 0, "empty\n", "")
        if args[0] == "age":
            assert "AWS_SECRET_ACCESS_KEY" not in kwargs["env"]
            assert "DATABASE_BACKUP_URL_OTHER" not in kwargs["env"]
            Path(args[args.index("--output") + 1]).write_bytes(b"decrypted dump")
        else:
            assert "secret" not in args[args.index("--dbname") + 1]
            assert Path(args[-1]).read_bytes() == b"decrypted dump"
            pass_file = Path(kwargs["env"]["PGPASSFILE"])
            assert pass_file.read_text(encoding="utf-8") == (
                "db.example.test:5432:registry_restore_check:backup:secret\n"
            )
            assert pass_file.stat().st_mode & 0o777 == 0o600
            assert "RESTORE_CHECK_DATABASE_URL" not in kwargs["env"]
            assert "PGPASSWORD" not in kwargs["env"]
            assert "AWS_SECRET_ACCESS_KEY" not in kwargs["env"]
            assert "DATABASE_BACKUP_URL_OTHER" not in kwargs["env"]
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setenv("RESTORE_CHECK_DATABASE_URL", "must-not-leak")
    monkeypatch.setenv("PGPASSWORD", "inherited-secret")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-secret")
    monkeypatch.setenv("DATABASE_BACKUP_URL_OTHER", "postgresql://other:secret@db/other")
    restore_encrypted_backup(
        "backup.dump.age",
        "/secure/age-identity",
        "postgresql://backup:secret@db.example.test:5432/registry_restore_check?sslmode=require",
        run=run,
    )

    assert [command[0][0] for command in commands] == ["psql", "age", "pg_restore"]
    assert commands[2][0][commands[2][0].index("--dbname") + 1] == (
        "postgresql://backup@db.example.test:5432/registry_restore_check?sslmode=require"
    )


def test_restore_rejects_non_disposable_database_before_commands():
    commands = []
    with pytest.raises(ValueError, match="'_restore_check'"):
        restore_encrypted_backup(
            "backup.dump.age",
            "/secure/age-identity",
            "postgresql://backup:secret@db.example.test:5432/production",
            run=lambda args, **kwargs: commands.append(args),
        )
    assert commands == []


def test_restore_rejects_query_database_override_before_commands():
    commands = []
    with pytest.raises(ValueError, match="cannot override the database name"):
        restore_encrypted_backup(
            "backup.dump.age",
            "/secure/age-identity",
            "postgresql://backup@db.example.test:5432/registry_restore_check?dbname=production",
            run=lambda args, **kwargs: commands.append(args),
        )
    assert commands == []


def test_restore_rejects_pgpass_line_injection_before_external_commands():
    commands = []
    with pytest.raises(ValueError, match="connection fields cannot contain line breaks"):
        restore_encrypted_backup(
            "backup.dump.age",
            "/secure/age-identity",
            "postgresql://backup%0Ainjected:secret@db.example.test:5432/registry_restore_check",
            run=lambda args, **kwargs: commands.append(args),
        )
    assert commands == []


def test_restore_refuses_nonempty_database_before_decrypting_or_restoring():
    commands = []

    def run(args, **kwargs):
        commands.append(args)
        if args[0] == "psql":
            return subprocess.CompletedProcess(args, 0, "nonempty\n", "")
        raise AssertionError("No decrypt or restore command may run for a nonempty target")

    with pytest.raises(ValueError, match="target is not empty"):
        restore_encrypted_backup(
            "backup.dump.age",
            "/secure/age-identity",
            "postgresql://backup@db.example.test:5432/registry_restore_check",
            run=run,
        )

    assert len(commands) == 1
    assert commands[0][0] == "psql"


def test_restore_requires_successful_empty_target_preflight():
    commands = []

    def run(args, **kwargs):
        commands.append(args)
        raise subprocess.CalledProcessError(1, args, stderr="connection failed")

    with pytest.raises(subprocess.CalledProcessError):
        restore_encrypted_backup(
            "backup.dump.age",
            "/secure/age-identity",
            "postgresql://backup@db.example.test:5432/registry_restore_check",
            run=run,
        )

    assert [command[0] for command in commands] == ["psql"]
