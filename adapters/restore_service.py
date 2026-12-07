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

from .backup_service import CommandRunner, validate_postgresql_database_url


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

    child_env = os.environ.copy()
    # Never allow inherited libpq credentials to override the explicit URL.
    child_env.pop("PGPASSWORD", None)
    child_env.pop("RESTORE_CHECK_DATABASE_URL", None)
    restore_dsn = database_url

    with tempfile.TemporaryDirectory(prefix="database-restore-check-") as temp_dir:
        os.chmod(temp_dir, 0o700)
        dump = Path(temp_dir) / "restore.dump"
        run(
            ["age", "--decrypt", "--identity", age_identity_file, "--output", str(dump), backup_file],
            check=True,
            capture_output=True,
            text=True,
            env=child_env,
        )

        if parsed.password is not None:
            username = unquote(parsed.username or "")
            password = unquote(parsed.password)
            if any(character in password for character in "\r\n"):
                raise ValueError("PostgreSQL password cannot contain a line break")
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
            if any(any(character in field for character in "\\r\\n") for field in fields):
                raise ValueError("PostgreSQL connection fields cannot contain line breaks")
            escaped = [
                field.replace("\\", "\\\\").replace(":", "\\:")
                for field in fields
            ]
            pass_file.write_text(":".join(escaped) + "\n", encoding="utf-8")
            os.chmod(pass_file, 0o600)
            child_env["PGPASSFILE"] = str(pass_file)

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
