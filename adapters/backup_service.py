"""PostgreSQL dump, age encryption, and S3-compatible upload mechanics.

Analogy: A courier collects a database dump, seals it in a tamper-evident
envelope (age encryption), and delivers only the sealed package to a warehouse
(S3). The plaintext dump never leaves the courier's private temporary vehicle
(temp directory), which is locked (mode 0o700) and emptied after delivery.
If the destination bucket lacks a non-empty prefix, the courier refuses the job.

Layer diagram:
    backup_service.py (dump -> encrypt -> upload service)
    ├── backup_postgresql_database() [public contract]
    │   ├── pg_dump --format=custom --no-owner [database dump]
    │   ├── age --encrypt --recipient [age encryption of the dump]
    │   └── aws s3 cp [upload ciphertext only to s3://bucket/prefix/...]
    ├── child_env with PGPASSFILE [password file for direct PostgreSQL URLs]
    └── tempfile.TemporaryDirectory(prefix="database-backup-") [private temp dir, mode 0o700]

Flow diagram (backup_postgresql_database):
    backup_postgresql_database(database_name, database_url, backup_uri, age_recipient)
    -> validate inputs [name, URL, recipient, s3:// URI, non-empty prefix]
    -> build object key [prefix/database_name-timestamp-pid.dump.age]
    -> create private temp dir [mode 0o700]
    -> if database URL has a password: write PGPASSFILE (mode 0o600), strip password from DSN
    -> run pg_dump --format=custom --no-owner --file <dump> <dsn>
    -> run age --encrypt --recipient <recipient> --output <encrypted> <dump>
    -> run aws s3 cp <encrypted> <key> [--endpoint-url ...] --only-show-errors
    -> temp dir removed automatically
    -> return key

Branched conditional flow (backup_postgresql_database):
    backup_postgresql_database(...)
    ├─► validate database_name / database_url / age_recipient / backup_uri
    │   ├─► invalid name → ValueError
    │   ├─► empty URL → ValueError
    │   ├─► empty recipient → ValueError
    │   ├─► not s3:// → ValueError
    │   └─► no prefix → ValueError
    ├─► database URL contains a password?
    │   ├─► yes → build PGPASSFILE (host:port:dbname:user:pass, escaped, mode 0o600)
    │   │       set PGPASSFILE env, strip password from DSN (safe_netloc)
    │   └─► no → run pg_dump with the URL as-is (relying on environment auth)
    ├─► pg_dump --format=custom --no-owner --file <dump> <dsn>
    │   └─► nonzero exit → subprocess.CalledProcessError propagates (run stops)
    ├─► age --encrypt --recipient <recipient> --output <encrypted> <dump>
    │   └─► nonzero exit → subprocess.CalledProcessError propagates (run stops)
    └─► aws s3 cp <encrypted> <key> [--endpoint-url <url>] --only-show-errors
        └─► nonzero exit → subprocess.CalledProcessError propagates (run stops)

This module exposes one public contract: backup_postgresql_database() -> str
returns the S3 key of the uploaded ciphertext. Plaintext exists only inside a
private temporary directory and is removed after completion.
"""

from __future__ import annotations

import hashlib  # Computes a streaming SHA-256 digest for uploaded ciphertext.
import json  # Parses S3 head-object metadata returned after upload.
import os  # Environment copy for the pg_dump child process; os.getpid() in the object key; os.chmod for temp dir and pass file.
import re  # Validates the database backup name characters (letters, numbers, hyphens, underscores).
import subprocess  # Runs pg_dump, age, and aws CLI; the injected `run` Callable substitutes in tests.
import tempfile  # TemporaryDirectory(prefix="database-backup-") holds the plaintext dump and ciphertext, then is removed.
from datetime import datetime, timezone  # Builds the UTC timestamp for the object key; `now` allows deterministic tests.
from pathlib import Path  # Filesystem paths for the dump, encrypted file, and PGPASSFILE inside the temp directory.
from urllib.parse import parse_qsl, quote, unquote, urlsplit, urlunsplit  # Parses PostgreSQL URLs and strips passwords into PGPASSFILE.

from .s3_retention import parse_s3_prefix
from ..ports.command_runner import CommandRunner


def _command_environment(*, postgres: bool = False, aws: bool = False) -> dict[str, str]:
    """Pass each external command only the environment it needs."""
    shared_names = {
        "PATH", "HOME", "LANG", "LC_ALL", "TMPDIR",
        "SSL_CERT_FILE", "SSL_CERT_DIR",
        "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
        "http_proxy", "https_proxy", "no_proxy",
    }
    environment = {
        key: value
        for key, value in os.environ.items()
        if key in shared_names
        or (postgres and key.startswith("PG"))
        or (aws and key.startswith("AWS_"))
    }
    # Credentials are supplied through a private PGPASSFILE, never PGPASSWORD.
    environment.pop("PGPASSWORD", None)
    return environment


class BackupIntegrityError(RuntimeError):
    """The uploaded ciphertext could not be verified against the local artifact."""


def _sha256_file(path: Path) -> str:
    """Hash a file incrementally without loading a potentially large dump into memory."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_postgresql_database_url(database_url: str):
    """Parse and validate a direct PostgreSQL URL accepted by pg_dump."""
    try:
        parsed = urlsplit(database_url)
        # Accessing .port validates malformed port syntax up front.
        _ = parsed.port
    except ValueError as error:
        raise ValueError("A valid direct PostgreSQL URL is required") from error
    if parsed.scheme not in {"postgres", "postgresql"} or not parsed.hostname or not parsed.path.strip("/"):
        raise ValueError("A direct PostgreSQL URL with a host and database name is required")
    if parsed.password is not None and not parsed.username:
        raise ValueError("A PostgreSQL URL password requires a username")
    query_parameters = parse_qsl(parsed.query, keep_blank_values=True)
    if parsed.fragment or any(key.casefold() == "password" for key, _ in query_parameters):
        raise ValueError("PostgreSQL URL fragments and query-string passwords are not accepted")
    if any(key.casefold() == "dbname" for key, _ in query_parameters):
        raise ValueError("PostgreSQL URL query parameters cannot override the database name")
    return parsed


# =============================================================================
# LIVE VERTICAL SLICES — ordered by PROJECT_STRUCTURE.md priority
# Shared URL validation is above. This is the dump/encrypt/upload operation
# called from backup_databases.py::run_configured_backups.
# =============================================================================
# SHARED CONTRACT — product backup jobs use this PostgreSQL dump/encrypt/upload operation.
# STANDALONE — prefer invoking database_backup; copy the mechanics only when the app must run without that package.
def backup_postgresql_database(
    database_name: str,
    database_url: str,
    backup_uri: str,
    age_recipient: str,
    *,
    endpoint_url: str | None = None,
    now: datetime | None = None,
    run: CommandRunner = subprocess.run,
) -> str:
    """Dump one PostgreSQL database, encrypt it, and upload ciphertext only."""
    # Validate the backup name: only safe characters, bounded length.
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", database_name):
        raise ValueError("Database backup name must use letters, numbers, hyphens, or underscores")
    # Require a direct PostgreSQL URL before starting any external process.
    parsed = validate_postgresql_database_url(database_url)
    # The age public recipient is needed to encrypt the dump before upload.
    if not age_recipient.strip():
        raise ValueError("An age public recipient is required")
    # The destination must be an S3-compatible bucket with a backup prefix.
    # Retention and upload must interpret the destination identically.
    parse_s3_prefix(backup_uri)
    instant = now or datetime.now(timezone.utc)
    timestamp = instant.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    # Object key embeds the database name, a UTC timestamp, and the PID so
    # concurrent backups of the same database never collide.
    key = f"{backup_uri.rstrip('/')}/{database_name}-{timestamp}-{os.getpid()}.dump.age"
    with tempfile.TemporaryDirectory(prefix="database-backup-") as temp_dir:
        # Lock the temp directory (owner-only) so plaintext dumps are not
        # readable by other users on the host.
        os.chmod(temp_dir, 0o700)
        dump = Path(temp_dir) / "database.dump"
        encrypted = Path(temp_dir) / "database.dump.age"
        child_env = _command_environment(postgres=True)
        dsn = database_url
        if parsed.password is not None:
            # Extract and unquote credentials; embed them in a PGPASSFILE so
            # the password never appears on the pg_dump command line.
            username = unquote(parsed.username or "")
            password = unquote(parsed.password)
            host_port = parsed.netloc.rsplit("@", 1)[-1]
            safe_netloc = f"{quote(username, safe='')}@{host_port}"
            # Rebuild the DSN without the embedded password; PGPASSFILE supplies it.
            dsn = urlunsplit((parsed.scheme, safe_netloc, parsed.path, parsed.query, parsed.fragment))
            pass_file = Path(temp_dir) / "pgpass"
            fields = [parsed.hostname or "", str(parsed.port or 5432), unquote(parsed.path.lstrip("/")), username, password]
            if any(any(character in field for character in "\r\n") for field in fields):
                raise ValueError("PostgreSQL connection fields cannot contain line breaks")
            escaped = [field.replace("\\", "\\\\").replace(":", "\\:") for field in fields]
            pass_file.write_text(":".join(escaped) + "\n", encoding="utf-8")
            os.chmod(pass_file, 0o600)
            child_env["PGPASSFILE"] = str(pass_file)
        # Dump to custom format, excluding ownership metadata for portability.
        run(["pg_dump", "--format=custom", "--no-owner", "--file", str(dump), dsn], check=True, env=child_env)
        # Encrypt the plaintext dump with age; only ciphertext leaves this host.
        run(
            ["age", "--encrypt", "--recipient", age_recipient, "--output", str(encrypted), str(dump)],
            check=True,
            env=_command_environment(),
        )
        command = ["aws"]
        if endpoint_url:
            command.extend(["--endpoint-url", endpoint_url])
        # Attach a digest of the encrypted artifact as object metadata. This is
        # checked against S3 after upload; plaintext is never sent to object storage.
        encrypted_sha256 = _sha256_file(encrypted)
        encrypted_size = encrypted.stat().st_size
        command.extend([
            "s3", "cp", str(encrypted), key,
            "--metadata", f"sha256={encrypted_sha256}",
            "--only-show-errors",
        ])
        aws_env = _command_environment(aws=True)
        run(command, check=True, env=aws_env)

        # Read back object metadata and size rather than treating a successful
        # upload command as proof that the expected artifact was stored.
        bucket, _prefix = parse_s3_prefix(backup_uri)
        object_key = key.removeprefix(f"s3://{bucket}/")
        head_command = ["aws"]
        if endpoint_url:
            head_command.extend(["--endpoint-url", endpoint_url])
        head_command.extend([
            "s3api", "head-object", "--bucket", bucket,
            "--key", object_key, "--output", "json",
        ])
        result = run(
            head_command, check=True, capture_output=True, text=True, env=aws_env
        )
        try:
            metadata_response = json.loads(result.stdout or "")
            metadata = {
                str(name).lower(): value
                for name, value in metadata_response["Metadata"].items()
            }
            remote_size = int(metadata_response["ContentLength"])
        except (AttributeError, KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
            raise BackupIntegrityError(
                "Uploaded backup metadata could not be verified"
            ) from error
        if remote_size != encrypted_size or metadata.get("sha256") != encrypted_sha256:
            raise BackupIntegrityError(
                "Uploaded backup size or SHA-256 metadata does not match the local artifact"
            )
    # Temporary directory (and plaintext dump) is removed automatically here.
    return key
