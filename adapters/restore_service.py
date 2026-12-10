"""Operator restore workflow for encrypted PostgreSQL backups.

The restore adapter keeps database passwords out of process arguments by
moving URL credentials into a private libpq PGPASSFILE. Restore targets must
use the explicit *_restore_check database-name suffix.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import quote, unquote, urlunsplit

from ..ports.command_runner import CommandRunner
from .backup_service import validate_postgresql_database_url


def _restore_command_environment(*, postgres: bool = False) -> dict[str, str]:
    """Keep restore subprocesses isolated from unrelated application secrets."""
    shared_names = {
        "PATH", "HOME", "LANG", "LC_ALL", "TMPDIR",
        "SSL_CERT_FILE", "SSL_CERT_DIR",
        "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
        "http_proxy", "https_proxy", "no_proxy",
    }
    environment = {
        key: value
        for key, value in os.environ.items()
        if key in shared_names or (postgres and key.startswith("PG"))
    }
    environment.pop("PGPASSWORD", None)
    return environment


RESTORE_TARGET_PREFLIGHT_SQL = """
SELECT CASE
    WHEN EXISTS (
        SELECT 1
        FROM pg_class AS relation
        JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace
        WHERE namespace.nspname NOT IN ('pg_catalog', 'information_schema')
          AND namespace.nspname NOT LIKE 'pg_toast%'
    )
    OR EXISTS (
        SELECT 1
        FROM pg_proc AS procedure
        JOIN pg_namespace AS namespace ON namespace.oid = procedure.pronamespace
        WHERE namespace.nspname NOT IN ('pg_catalog', 'information_schema')
          AND namespace.nspname NOT LIKE 'pg_toast%'
    )
    OR EXISTS (
        SELECT 1
        FROM pg_type AS type
        JOIN pg_namespace AS namespace ON namespace.oid = type.typnamespace
        WHERE namespace.nspname NOT IN ('pg_catalog', 'information_schema')
          AND namespace.nspname NOT LIKE 'pg_toast%'
          AND type.typtype <> 'p'
    )
    OR EXISTS (
        SELECT 1
        FROM pg_namespace
        WHERE nspname NOT IN ('pg_catalog', 'information_schema', 'public')
          AND nspname NOT LIKE 'pg_toast%'
    )
    THEN 'nonempty'
    ELSE 'empty'
END;
"""


# SECURITY TYPE: destructive-operation guard; refuse restore into a non-empty database.
def _verify_empty_restore_target(
    restore_dsn: str,
    child_env: dict[str, str],
    run: CommandRunner,
) -> None:
    """Refuse restore unless PostgreSQL confirms the target has no user objects."""
    result = run(
        [
            "psql", "--dbname", restore_dsn,
            "--tuples-only", "--no-align",
            "--set=ON_ERROR_STOP=1",
            "--command", RESTORE_TARGET_PREFLIGHT_SQL,
        ],
        check=True,
        capture_output=True,
        text=True,
        env=child_env,
    )
    if (result.stdout or "").strip() != "empty":
        raise ValueError(
            "Restore target is not empty; create a new disposable database before restoring"
        )


# SECURITY TYPE: restore-target protection, secret isolation, and encrypted-at-rest handling.
def restore_encrypted_backup(
    backup_file: str,
    age_identity_file: str,
    database_url: str,
    *,
    run: CommandRunner = subprocess.run,
) -> None:
    """Decrypt and restore one backup into an explicitly disposable database."""
    parsed = validate_postgresql_database_url(database_url)
    database_name = unquote(parsed.path.lstrip("/"))
    if not database_name.endswith("_restore_check"):
        raise ValueError(
            "Restore target database name must end with '_restore_check'; "
            "use a newly created disposable database"
        )

    child_env = _restore_command_environment(postgres=True)
    age_env = _restore_command_environment()
    restore_dsn = database_url

    with tempfile.TemporaryDirectory(prefix="database-restore-check-") as temp_dir:
        os.chmod(temp_dir, 0o700)

        if parsed.password is not None:
            username = unquote(parsed.username or "")
            password = unquote(parsed.password)
            host_port = parsed.netloc.rsplit("@", 1)[-1]
            safe_netloc = f"{quote(username, safe='')}@{host_port}"
            restore_dsn = urlunsplit(
                (parsed.scheme, safe_netloc, parsed.path, parsed.query, parsed.fragment)
            )
            pass_file = Path(temp_dir) / "pgpass"
            fields = [
                parsed.hostname or "",
                str(parsed.port or 5432),
                database_name,
                username,
                password,
            ]
            if any(any(character in field for character in "\r\n") for field in fields):
                raise ValueError("PostgreSQL connection fields cannot contain line breaks")
            escaped = [
                field.replace("\\", "\\\\").replace(":", "\\:")
                for field in fields
            ]
            pass_file.write_text(":".join(escaped) + "\n", encoding="utf-8")
            os.chmod(pass_file, 0o600)
            child_env["PGPASSFILE"] = str(pass_file)

        # A name suffix and typed confirmation are not proof of disposability.
        # Query the selected database before decrypting or writing any backup data.
        _verify_empty_restore_target(restore_dsn, child_env, run)

        dump = Path(temp_dir) / "restore.dump"
        run(
            ["age", "--decrypt", "--identity", age_identity_file, "--output", str(dump), backup_file],
            check=True,
            capture_output=True,
            text=True,
            env=age_env,
        )
        run(
            [
                "pg_restore",
                "--dbname",
                restore_dsn,
                "--no-owner",
                "--exit-on-error",
                str(dump),
            ],
            check=True,
            capture_output=True,
            text=True,
            env=child_env,
        )


def main() -> None:
    """Run the operator restore check from deployment environment variables."""
    restore_encrypted_backup(
        os.environ["BACKUP_FILE"],
        os.environ["AGE_IDENTITY_FILE"],
        os.environ["RESTORE_CHECK_DATABASE_URL"],
    )


if __name__ == "__main__":
    main()
