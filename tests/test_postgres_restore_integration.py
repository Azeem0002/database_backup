from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import pytest

from database_backup.adapters.backup_service import backup_postgresql_database
from database_backup.adapters.restore_service import restore_encrypted_backup


BASE_DATABASE_URL = os.getenv("DATABASE_BACKUP_INTEGRATION_URL", "")
REQUIRED_BINARIES = ("pg_dump", "pg_restore", "psql", "age", "age-keygen")
INTEGRATION_AVAILABLE = bool(BASE_DATABASE_URL) and all(
    shutil.which(binary) for binary in REQUIRED_BINARIES
)


pytestmark = pytest.mark.skipif(
    not INTEGRATION_AVAILABLE,
    reason="requires PostgreSQL client tools, age, and DATABASE_BACKUP_INTEGRATION_URL",
)


def _database_url(database_name: str) -> str:
    parsed = urlsplit(BASE_DATABASE_URL)
    return urlunsplit((parsed.scheme, parsed.netloc, f"/{database_name}", parsed.query, ""))


def _psql(database_url: str, sql: str, env: dict[str, str]) -> str:
    result = subprocess.run(
        [
            "psql", "--dbname", database_url,
            "--set=ON_ERROR_STOP=1",
            "--tuples-only", "--no-align",
            "--command", sql,
        ],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    return result.stdout.strip()


def test_real_postgres_dump_age_encryption_and_restore_round_trip(tmp_path: Path):
    """Exercise real pg_dump, age, psql preflight, and pg_restore; fake only S3."""
    base = urlsplit(BASE_DATABASE_URL)
    assert base.scheme in {"postgres", "postgresql"} and base.path.strip("/")
    database_suffix = uuid4().hex[:10]
    source_name = f"backup_source_{database_suffix}"
    target_name = f"backup_{database_suffix}_restore_check"
    source_url = _database_url(source_name)
    target_url = _database_url(target_name)
    env = {**os.environ, "PGPASSWORD": os.getenv("DATABASE_BACKUP_INTEGRATION_PASSWORD", "postgres")}

    try:
        _psql(BASE_DATABASE_URL, f'CREATE DATABASE "{source_name}"', env)
        _psql(BASE_DATABASE_URL, f'CREATE DATABASE "{target_name}"', env)
        _psql(
            source_url,
            "CREATE TABLE recovery_probe (id integer PRIMARY KEY, payload text NOT NULL); "
            "INSERT INTO recovery_probe VALUES (1, 'round-trip-ok'), (2, 'integrity-checked');",
            env,
        )

        identity = tmp_path / "age-identity.txt"
        subprocess.run(["age-keygen", "-o", str(identity)], check=True, capture_output=True, text=True)
        recipient_result = subprocess.run(
            ["age-keygen", "-y", str(identity)],
            check=True,
            capture_output=True,
            text=True,
        )
        recipient = recipient_result.stdout.strip()
        assert recipient.startswith("age1")

        remote_artifact = tmp_path / "uploaded-backup.dump.age"
        remote_metadata: dict[str, object] = {}

        def command_runner(args, **kwargs):
            if args[0] != "aws":
                return subprocess.run(args, **kwargs)

            if "s3" in args and "cp" in args:
                source = Path(args[args.index("cp") + 1])
                remote_artifact.write_bytes(source.read_bytes())
                remote_metadata.update({
                    "ContentLength": remote_artifact.stat().st_size,
                    "Metadata": {
                        "sha256": hashlib.sha256(remote_artifact.read_bytes()).hexdigest()
                    },
                })
                return subprocess.CompletedProcess(args, 0, "", "")

            if "s3api" in args and "head-object" in args:
                return subprocess.CompletedProcess(args, 0, json.dumps(remote_metadata), "")

            raise AssertionError(f"Unexpected AWS command: {args}")

        backup_postgresql_database(
            source_name,
            source_url,
            "s3://integration-bucket/database-backups",
            recipient,
            run=command_runner,
        )
        assert remote_artifact.is_file()
        assert remote_artifact.stat().st_size > 0

        # Restore the bytes captured by the fake object-store boundary, not the
        # temporary local artifact that backup_postgresql_database has removed.
        restore_encrypted_backup(
            str(remote_artifact),
            str(identity),
            target_url,
            run=command_runner,
        )

        rows = _psql(
            target_url,
            "SELECT id || ':' || payload FROM recovery_probe ORDER BY id",
            env,
        )
        assert rows.splitlines() == [
            "1:round-trip-ok",
            "2:integrity-checked",
        ]
    finally:
        for database_name in (target_name, source_name):
            try:
                _psql(
                    BASE_DATABASE_URL,
                    f'DROP DATABASE IF EXISTS "{database_name}" WITH (FORCE)',
                    env,
                )
            except subprocess.CalledProcessError:
                pass
