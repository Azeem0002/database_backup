"""Safe operations over encrypted backup objects stored in S3-compatible storage."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from datetime import datetime, timezone
from urllib.parse import urlsplit

from .s3_retention import _aws_command_environment, _aws_s3api_args, parse_s3_prefix
from .s3_retention import configure_backup_lifecycle
from .restore_service import restore_encrypted_backup
from ..domain.validation import validate_database_name


def _backup_prefix() -> str:
    prefix = os.environ.get("BACKUP_S3_URI", "").rstrip("/")
    parse_s3_prefix(prefix)
    return prefix + "/"


def _run_aws(*arguments: str) -> subprocess.CompletedProcess[str]:
    endpoint_url = os.environ.get("S3_ENDPOINT_URL") or None
    return subprocess.run(
        _aws_s3api_args(endpoint_url, *arguments), check=True, capture_output=True,
        text=True, env=_aws_command_environment(),
    )


def list_backup_objects() -> list[dict[str, object]]:
    """List a bounded set of encrypted objects under the configured product prefix."""
    prefix_uri = _backup_prefix()
    bucket, prefix = parse_s3_prefix(prefix_uri)
    objects: list[dict[str, object]] = []
    continuation_token: str | None = None
    # Bound provider work and response size while honoring pagination for normal history.
    for _ in range(20):
        arguments = ["list-objects-v2", "--bucket", bucket, "--prefix", prefix, "--max-keys", "1000", "--output", "json"]
        if continuation_token:
            arguments.extend(["--continuation-token", continuation_token])
        payload = json.loads(_run_aws(*arguments).stdout or "{}")
        contents = payload.get("Contents", []) if isinstance(payload, dict) else []
        objects.extend(
            {"key": f"s3://{bucket}/{item['Key']}", "size_bytes": int(item["Size"]),
             "last_modified": str(item["LastModified"])}
            for item in contents
            if isinstance(item, dict) and isinstance(item.get("Key"), str)
            and item["Key"].endswith(".dump.age") and item.get("Size") is not None
        )
        continuation_token = payload.get("NextContinuationToken") if isinstance(payload, dict) else None
        if not continuation_token:
            break
    return objects


def configure_backup_retention_tiers(
    *, daily_days: int, weekly_days: int, monthly_days: int,
) -> None:
    """Apply verified lifecycle rules to root, daily, weekly and monthly prefixes."""
    root = _backup_prefix().rstrip("/")
    endpoint_url = os.environ.get("S3_ENDPOINT_URL") or None
    rule_id = os.environ.get("BACKUP_LIFECYCLE_RULE_ID", "database-backup-retention")
    # Keep the old root rule as a long safety cap while specific tier rules expire sooner.
    configure_backup_lifecycle(
        root, max(daily_days, weekly_days, monthly_days), endpoint_url=endpoint_url,
        rule_id=rule_id,
    )
    for tier, retention in (("daily", daily_days), ("weekly", weekly_days), ("monthly", monthly_days)):
        configure_backup_lifecycle(
            f"{root}/{tier}", retention, endpoint_url=endpoint_url,
            rule_id=f"{rule_id}-{tier}",
        )


def preserve_scheduled_backup_tiers(keys: list[str], *, now: datetime | None = None) -> list[str]:
    """Copy encrypted daily objects to stable weekly/monthly keys using S3 server-side copy."""
    root = _backup_prefix().rstrip("/") + "/daily/"
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    iso_year, iso_week, _ = current.isocalendar()
    copied: list[str] = []
    for source in keys:
        if not source.startswith(root) or not source.endswith(".dump.age"):
            raise ValueError("Scheduled backup artifact is outside the daily tier")
        basename = source.rsplit("/", 1)[-1]
        match = re.fullmatch(r"([A-Za-z0-9_-]{1,80})-\d{8}T\d{12}Z-\d+\.dump\.age", basename)
        if not match:
            raise ValueError("Scheduled backup artifact has an invalid database label")
        database_name = match.group(1)
        for tier, period in (("weekly", f"{iso_year}-W{iso_week:02d}"), ("monthly", current.strftime("%Y-%m"))):
            target = f"{_backup_prefix().rstrip('/')}/{tier}/{period}/{database_name}.dump.age"
            command = ["aws"]
            endpoint_url = os.environ.get("S3_ENDPOINT_URL") or None
            if endpoint_url:
                command.extend(["--endpoint-url", endpoint_url])
            subprocess.run(
                [*command, "s3", "cp", source, target, "--only-show-errors"],
                check=True, capture_output=True, text=True, env=_aws_command_environment(),
            )
            copied.append(target)
    return copied


def _validate_backup_key(key: str) -> tuple[str, str, str | None]:
    expected_prefix = _backup_prefix()
    if not key.startswith(expected_prefix) or "\n" in key or "\r" in key:
        raise ValueError("Backup key is outside the configured storage prefix")
    bucket, _ = parse_s3_prefix(expected_prefix)
    object_key = key.removeprefix(f"s3://{bucket}/")
    endpoint_url = os.environ.get("S3_ENDPOINT_URL") or None
    return bucket, object_key, endpoint_url


def _download_backup_object(key: str, local_file: Path, endpoint_url: str | None) -> None:
    """Place only one prefix-validated ciphertext artifact in a private temp directory."""
    command = ["aws"]
    if endpoint_url:
        command.extend(["--endpoint-url", endpoint_url])
    command.extend(["s3", "cp", key, str(local_file), "--only-show-errors"])
    subprocess.run(command, check=True, capture_output=True, text=True, env=_aws_command_environment())


def _age_identity_path() -> str:
    """Resolve the service-mounted private age identity without reading its contents."""
    value = os.environ.get("DATABASE_BACKUP_AGE_IDENTITY_FILE", "").strip()
    if not value or not Path(value).is_file():
        raise RuntimeError("A mounted age identity is required for archive verification and staging restore")
    return value


def _verification_command_environment() -> dict[str, str]:
    """Keep cloud credentials out of age and PostgreSQL archive parser subprocesses."""
    safe_names = {
        "PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR",
    }
    return {key: value for key, value in os.environ.items() if key in safe_names}


def verify_backup_object(key: str) -> dict[str, object]:
    """Independently download, hash, decrypt and parse one PostgreSQL archive."""
    bucket, object_key, endpoint_url = _validate_backup_key(key)
    head = subprocess.run(
        _aws_s3api_args(endpoint_url, "head-object", "--bucket", bucket, "--key", object_key, "--output", "json"),
        check=True, capture_output=True, text=True, env=_aws_command_environment(),
    )
    metadata = json.loads(head.stdout or "{}").get("Metadata", {})
    expected_digest = str(metadata.get("sha256") or "").casefold()
    expected_size = int(json.loads(head.stdout or "{}").get("ContentLength", -1))
    if len(expected_digest) != 64:
        raise RuntimeError("Stored backup integrity metadata is unavailable")
    with tempfile.TemporaryDirectory(prefix="database-backup-verify-") as temporary_directory:
        os.chmod(temporary_directory, 0o700)
        local_file = Path(temporary_directory) / "backup.dump.age"
        _download_backup_object(key, local_file, endpoint_url)
        digest = hashlib.sha256()
        size = 0
        with local_file.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                size += len(chunk)
                digest.update(chunk)
        digest_matches = size == expected_size and digest.hexdigest() == expected_digest
        if not digest_matches:
            return {"verified": False, "archive_valid": False, "size_bytes": size, "sha256": digest.hexdigest()}
        decrypted = Path(temporary_directory) / "backup.dump"
        subprocess.run(
            ["age", "--decrypt", "--identity", _age_identity_path(), "--output", str(decrypted), str(local_file)],
            check=True, capture_output=True, text=True, env=_verification_command_environment(),
        )
        # Parsing the archive table proves successful decryption yielded a PostgreSQL custom archive.
        subprocess.run(
            ["pg_restore", "--list", str(decrypted)], check=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
            env=_verification_command_environment(),
        )
    return {"verified": True, "archive_valid": True, "size_bytes": size, "sha256": digest.hexdigest()}


def restore_backup_to_staging(key: str, database_name: str) -> None:
    """Restore a selected encrypted artifact to its configured empty disposable target."""
    validate_database_name(database_name)
    basename = key.rsplit("/", 1)[-1]
    daily_match = re.fullmatch(r"([A-Za-z0-9_-]{1,80})-\d{8}T\d{12}Z-\d+\.dump\.age", basename)
    tier_match = re.fullmatch(r"([A-Za-z0-9_-]{1,80})\.dump\.age", basename)
    selected_database = daily_match.group(1) if daily_match else tier_match.group(1) if tier_match else None
    if selected_database != database_name:
        raise ValueError("The selected artifact does not match the requested staging database")
    target_variable = f"DATABASE_BACKUP_STAGING_URL_{database_name.upper().replace('-', '_')}"
    target_url = os.environ.get(target_variable, "").strip()
    if not target_url:
        raise RuntimeError("The staging database target is not configured")
    _, _, endpoint_url = _validate_backup_key(key)
    with tempfile.TemporaryDirectory(prefix="database-backup-staging-") as temporary_directory:
        os.chmod(temporary_directory, 0o700)
        encrypted = Path(temporary_directory) / "backup.dump.age"
        _download_backup_object(key, encrypted, endpoint_url)
        # Refuse restore unless a fresh download matches metadata and decrypts as a valid archive.
        verified = verify_backup_object(key)
        if not verified["verified"]:
            raise RuntimeError("Selected staging backup failed independent integrity verification")
        restore_encrypted_backup(str(encrypted), _age_identity_path(), target_url)


def create_encrypted_backup_download_url(key: str) -> dict[str, object]:
    """Create a short-lived HTTPS capability URL for ciphertext only."""
    if not key.startswith(_backup_prefix()) or "\n" in key or "\r" in key:
        raise ValueError("Backup key is outside the configured storage prefix")
    endpoint_url = os.environ.get("S3_ENDPOINT_URL") or None
    command = ["aws"]
    if endpoint_url:
        command.extend(["--endpoint-url", endpoint_url])
    command.extend(["s3", "presign", key, "--expires-in", "300"])
    result = subprocess.run(command, check=True, capture_output=True, text=True, env=_aws_command_environment())
    url = result.stdout.strip()
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.netloc or parts.username or parts.password:
        raise RuntimeError("Storage provider did not return a safe HTTPS download URL")
    return {"url": url, "expires_in_seconds": 300}
