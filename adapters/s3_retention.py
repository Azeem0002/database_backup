"""Version-aware S3-compatible lifecycle setup shared by database backups.

Analogy: A warehouse receiving clerk inspects a storage bay before accepting
deliveries. If the bay lacks versioning (safety seals) or has overly strict
lock rules, no backup is stored — fail closed. Once the bay passes inspection,
the clerk posts expiration labels scoped to one aisle (prefix) and leaves all
other aisles' labels untouched.

Layer diagram:
    s3_retention.py (prefix-scoped retention service)
    ├── parse_s3_prefix() [bucket + non-empty prefix from s3:// URI]
    ├── lifecycle_rule() [current expire at retention-1 days; noncurrent at 1 day]
    ├── configured_retention_days() [shared 2-3650 bounds + consumer min/max]
    ├── merge_lifecycle_rule() [replace owned rule ID, preserve unrelated rules]
    └── configure_backup_lifecycle() [verify versioning/lock, apply rule, verify]
        ├── aws get-bucket-versioning
        ├── aws get-object-lock-configuration
        ├── aws get-bucket-lifecycle-configuration
        └── aws put-bucket-lifecycle-configuration + get-bucket-lifecycle-configuration

Flow diagram (configure_backup_lifecycle):
    configure_backup_lifecycle(backup_uri, retention_days)
    -> parse_s3_prefix() [bucket, prefix]
    -> lifecycle_rule() [expected rule]
    -> get-bucket-versioning [must be Enabled else BackupConfigurationError]
    -> get-object-lock-configuration [default retention <= retention_days else error]
    -> get-bucket-lifecycle-configuration [existing rules or empty]
    -> merge_lifecycle_rule() [replace owned rule ID, keep others]
    -> put-bucket-lifecycle-configuration()
    -> get-bucket-lifecycle-configuration() [verify rule present]

Branched conditional flow (configure_backup_lifecycle):
    configure_backup_lifecycle(backup_uri, retention_days, run)
    ├─► parse_s3_prefix(backup_uri)
    │   ├─► not s3:// → ValueError
    │   ├─► no bucket or prefix → ValueError
    │   └─► return (bucket, prefix)
    ├─► get-bucket-versioning
    │   ├─► subprocess error / unparseable JSON → BackupConfigurationError("Unable to verify bucket versioning")
    │   ├─► Status != Enabled → BackupConfigurationError("Bucket versioning must be enabled...")
    │   └─► Status == Enabled → continue
    ├─► get-object-lock-configuration (check=False)
    │   ├─► returncode 0 → parse DefaultRetention.Days/Years; Days > retention_days or Years > 0 → error
    │   ├─► returncode != 0 AND (NoSuchObjectLockConfiguration or ObjectLockConfigurationNotFoundError) → skip (no lock configured)
    │   └─► returncode != 0 AND other error → BackupConfigurationError("Unable to verify bucket Object Lock retention")
    ├─► get-bucket-lifecycle-configuration (check=False)
    │   ├─► returncode 0 → parse existing rules list
    │   ├─► NoSuchLifecycleConfiguration → existing = {"Rules": []}
    │   └─► other error → BackupConfigurationError("Unable to read bucket lifecycle configuration")
    ├─► merge_lifecycle_rule(existing, expected_rule) [replace owned rule ID, keep all other rules]
    ├─► put-bucket-lifecycle-configuration() [write merged configuration]
    ├─► get-bucket-lifecycle-configuration() [read back to verify]
    └─► expected_rule not in returned rules → BackupConfigurationError("Bucket lifecycle rule did not match...")

This module exposes one public contract: configure_backup_lifecycle() verifies and
applies prefix-scoped retention. It raises BackupConfigurationError on any unsafe
or unverifiable state (fail closed).
"""

from __future__ import annotations

import json  # Parses AWS CLI JSON output for versioning, Object Lock, and lifecycle configurations.
import os  # Reads consumer retention bounds (BACKUP_RETENTION_MIN_DAYS/MAX_DAYS) in configured_retention_days().
import re  # Validates lifecycle rule ID characters; used by lifecycle_rule() for ID safety.
import subprocess  # Runs aws s3api commands; the injected `run` Callable substitutes for subprocess.run in tests.
from ..ports.command_runner import CommandRunner
from urllib.parse import urlsplit
from typing import cast  # Type of the injectable `run` parameter (CommandRunner substitute) in configure_backup_lifecycle()


def _aws_command_environment() -> dict[str, str]:
    """Pass AWS CLI only shared runtime settings and AWS-specific credentials."""
    shared_names = {
        "PATH", "HOME", "LANG", "LC_ALL", "TMPDIR",
        "SSL_CERT_FILE", "SSL_CERT_DIR",
        "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
        "http_proxy", "https_proxy", "no_proxy",
    }
    return {
        key: value
        for key, value in os.environ.items()
        if key in shared_names or key.startswith("AWS_")
    }


class BackupConfigurationError(RuntimeError):
    """Backup retention or object-store configuration is unsafe or unavailable."""


# ============================================
# Shared contract - prefix parsing and retention rule construction
# ============================================
# Mental model: The destination must be a bucket plus a non-empty object prefix.
# Versioning and lifecycle are bucket-level concepts; retention is scoped to the
# backup prefix so unrelated bucket objects are never touched. The rule expires
# current versions one day before the retention cap and noncurrent versions
# after one day, matching the documented retention contract.

# SHARED CONTRACT — validates the scoped destination used by backup retention.
# STANDALONE — copy unchanged only with a local backup-retention implementation.
# SECURITY TYPE: destination validation; constrain lifecycle and upload scope to a bucket prefix.
def parse_s3_prefix(uri: str) -> tuple[str, str]:
    """Return bucket and non-empty object prefix from an s3:// URI."""
    if not uri.startswith("s3://"):
        raise ValueError("BACKUP_S3_URI must start with s3://")
    try:
        parsed = urlsplit(uri)
        bucket = parsed.netloc
        prefix = parsed.path.lstrip("/").rstrip("/")
    except ValueError as error:
        raise ValueError("BACKUP_S3_URI is malformed") from error
    # Bucket URIs cannot contain credentials, ports, query strings, fragments,
    # or whitespace; accepting them would make retention and upload targets diverge.
    if (not bucket or "@" in bucket or ":" in bucket or any(character.isspace() for character in bucket)
            or parsed.query or parsed.fragment):
        raise ValueError("BACKUP_S3_URI must contain only a bucket and object prefix")
    if not prefix:
        raise ValueError("BACKUP_S3_URI must identify a non-empty backup prefix")
    return bucket, prefix + "/"


# SHARED CONTRACT — creates the safe version-aware rule used by the backup service.
# STANDALONE — copy unchanged only when the local deployment owns bucket lifecycle setup.
def lifecycle_rule(prefix: str, retention_days: int, rule_id: str) -> dict[str, object]:
    """Build a rule that expires current and noncurrent versions within policy."""
    # Reject booleans (subclass of int) and enforce the shared 2-3650 day cap.
    if isinstance(retention_days, bool) or not 2 <= retention_days <= 3650:
        raise ValueError("Backup retention must be an integer from 2 to 3650 days")
    # Rule IDs may only contain safe filename characters.
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,255}", rule_id):
        raise ValueError("Lifecycle rule ID contains unsupported characters")
    return {
        "ID": rule_id,
        "Status": "Enabled",
        "Filter": {"Prefix": prefix},
        # Current objects expire one day before the retention cap.
        "Expiration": {"Days": retention_days - 1},
        # Noncurrent versions expire after one day.
        "NoncurrentVersionExpiration": {"NoncurrentDays": 1},
    }


# SHARED CONTRACT — enforces safe backup-retention bounds for callers.
# STANDALONE — copy unchanged and pass local policy bounds when required.
def configured_retention_days(raw_days: str, *, minimum: int = 2, maximum: int = 3650) -> int:
    """Validate shared safe bounds plus optional consumer-specific bounds."""
    try:
        days = int(raw_days)
        lower = int(os.environ.get("BACKUP_RETENTION_MIN_DAYS", str(minimum)))
        upper = int(os.environ.get("BACKUP_RETENTION_MAX_DAYS", str(maximum)))
    except ValueError as error:
        raise ValueError("Backup retention and its bounds must be whole numbers") from error
    # Consumer bounds must stay inside the shared 2-3650 day limits and be ordered.
    if lower < minimum or upper > maximum or lower > upper:
        raise ValueError(f"Consumer retention bounds must remain within {minimum} to {maximum} days")
    if not lower <= days <= upper:
        raise ValueError(f"Backup retention must be between {lower} and {upper} days")
    return days


# SHARED CONTRACT — preserves unrelated bucket rules while replacing the owned rule.
# STANDALONE — copy unchanged with the local retention setup.
def merge_lifecycle_rule(existing: dict[str, object], rule: dict[str, object]) -> dict[str, object]:
    """Replace only the matching rule and preserve all unrelated bucket rules."""
    rules = existing.get("Rules", [])
    if not isinstance(rules, list) or any(not isinstance(item, dict) for item in rules):
        raise BackupConfigurationError("Bucket lifecycle response has an invalid Rules list")
    # Drop any existing rule with the same ID so the owned rule is replaced, not duplicated.
    kept = [item for item in rules if item.get("ID") != rule["ID"]]
    return {**existing, "Rules": [*kept, rule]}


# ============================================
# Shared contract - lifecycle application and verification
# ============================================
# Mental model: Before any write, the module proves the bucket is safe to write
# retention to: versioning enabled, Object Lock defaults not stricter than the
# retention cap, and the existing lifecycle configuration readable. The rule is
# then merged in (owned rule replaced, unrelated rules preserved) and read back
# to verify it actually landed. Any failure at any step raises
# BackupConfigurationError — never silently proceed with unverified retention.

# SHARED CONTRACT — verifies and applies prefix-scoped retention for backup objects.
# STANDALONE — call this shared service or copy it only when the app owns backup deployment.
def configure_backup_lifecycle(
    backup_uri: str,
    retention_days: int,
    *,
    endpoint_url: str | None = None,
    rule_id: str = "database-backup-retention",
    run: CommandRunner = subprocess.run,
) -> None:
    """Verify and apply scoped retention, unless external management is explicit."""
    bucket, prefix = parse_s3_prefix(backup_uri)
    expected_rule = lifecycle_rule(prefix, retention_days, rule_id)

    # Backblaze's web-console scoped Read/Write keys can upload and inspect
    # objects but do not expose bucket lifecycle-management capabilities.
    # In external mode, lifecycle rules must be managed separately by the
    # operator; do not pretend they were applied or verified here.
    lifecycle_mode = os.environ.get("BACKUP_LIFECYCLE_MODE", "managed").strip().lower()
    if lifecycle_mode not in {"managed", "external"}:
        raise BackupConfigurationError("BACKUP_LIFECYCLE_MODE must be 'managed' or 'external'")
    if lifecycle_mode == "external":
        return

    def aws(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        # Build an aws s3api call with bucket, JSON output, and optional endpoint.
        return run(
            _aws_s3api_args(endpoint_url, *args, "--bucket", bucket, "--output", "json"),
            check=check,
            capture_output=True,
            text=True,
            env=_aws_command_environment(),
        )

    # Prove versioning is enabled before touching retention — fail closed otherwise.
    try:
        versioning = json.loads(aws("get-bucket-versioning").stdout or "{}")
    except (subprocess.CalledProcessError, json.JSONDecodeError) as error:
        raise BackupConfigurationError("Unable to verify bucket versioning") from error
    if versioning.get("Status") != "Enabled":
        raise BackupConfigurationError("Bucket versioning must be enabled before enforcing backup retention")

    # Object Lock defaults must not be stricter than the retention cap.
    lock_result = aws("get-object-lock-configuration", check=False)
    if lock_result.returncode == 0:
        try:
            lock = json.loads(lock_result.stdout or "{}")
            if not isinstance(lock, dict):
                raise ValueError("Object Lock configuration must be an object")
            configuration = lock.get("ObjectLockConfiguration", {})
            if not isinstance(configuration, dict):
                raise ValueError("Object Lock configuration has invalid shape")
            rule = configuration.get("Rule", {})
            if not isinstance(rule, dict):
                raise ValueError("Object Lock rule has invalid shape")
            default = rule.get("DefaultRetention", {})
            if not isinstance(default, dict):
                raise ValueError("Object Lock default retention has invalid shape")
            days = int(default.get("Days", 0))
            years = int(default.get("Years", 0))
        except (json.JSONDecodeError, TypeError, ValueError) as error:
            raise BackupConfigurationError("Unable to parse bucket Object Lock configuration") from error
        # Days > retention_days or any Years setting would outlive/out-retain the cap.
        if days > retention_days or years > 0:
            raise BackupConfigurationError("Bucket default Object Lock retention exceeds BACKUP_RETENTION_DAYS")
    # Absence of Object Lock configuration is acceptable (no lock configured).
    elif "NoSuchObjectLockConfiguration" not in lock_result.stderr and "ObjectLockConfigurationNotFoundError" not in lock_result.stderr:
        raise BackupConfigurationError("Unable to verify bucket Object Lock retention")

    # Read the existing lifecycle configuration, or start empty if none exists.
    lifecycle_result = aws("get-bucket-lifecycle-configuration", check=False)
    if lifecycle_result.returncode == 0:
        try:
            existing = json.loads(lifecycle_result.stdout or "{}")
        except json.JSONDecodeError as error:
            raise BackupConfigurationError("Unable to parse bucket lifecycle configuration") from error
    elif "NoSuchLifecycleConfiguration" in lifecycle_result.stderr:
        existing = {"Rules": []}
    else:
        # Any other error means we cannot safely read the current state — fail closed.
        raise BackupConfigurationError("Unable to read bucket lifecycle configuration")

    if not isinstance(existing, dict):
        raise BackupConfigurationError("Bucket lifecycle configuration is not a valid object")
    try:
        # Replace only the owned rule ID; preserve every unrelated bucket rule.
        desired = merge_lifecycle_rule(cast(dict[str, object], existing), expected_rule)
        configuration_json = json.dumps(desired, separators=(",", ":"))
        run(
            _aws_s3api_args(endpoint_url, "put-bucket-lifecycle-configuration", "--bucket", bucket,
                            "--lifecycle-configuration", configuration_json),
            check=True,
            capture_output=True,
            text=True,
            env=_aws_command_environment(),
        )
        # Read back the applied configuration to verify the rule actually landed.
        verified = json.loads(aws("get-bucket-lifecycle-configuration").stdout or "{}")
    except (subprocess.CalledProcessError, json.JSONDecodeError, BackupConfigurationError) as error:
        raise BackupConfigurationError("Unable to apply or verify backup lifecycle configuration") from error
    if not isinstance(verified, dict) or not isinstance(verified.get("Rules", []), list):
        raise BackupConfigurationError("Verified bucket lifecycle configuration has an invalid shape")
    rules = verified.get("Rules", [])
    # The expected rule must be present in the verified result; otherwise retention is unverified.
    if expected_rule not in rules:
        raise BackupConfigurationError("Bucket lifecycle rule did not match the requested backup retention")


def _aws_s3api_args(endpoint_url: str | None, *arguments: str) -> list[str]:
    """Build an aws s3api command prefix with optional endpoint URL."""
    prefix = ["aws"]
    if endpoint_url:
        prefix.extend(["--endpoint-url", endpoint_url])
    return [*prefix, "s3api", *arguments]


# SHARED SERVICE CLI — standalone apps may invoke this command with their own deployment settings.
def main() -> None:
    """Configure the required prefix retention from the deployment environment."""
    backup_uri = os.environ.get("BACKUP_S3_URI", "")
    raw_days = os.environ.get("BACKUP_RETENTION_DAYS", "90")
    try:
        days = configured_retention_days(raw_days)
    except ValueError as error:
        raise BackupConfigurationError(str(error)) from error
    configure_backup_lifecycle(
        backup_uri,
        days,
        endpoint_url=os.environ.get("S3_ENDPOINT_URL") or None,
        rule_id=os.environ.get("BACKUP_LIFECYCLE_RULE_ID", "database-backup-retention"),
    )
    bucket, prefix = parse_s3_prefix(backup_uri)
    if os.environ.get("BACKUP_LIFECYCLE_MODE", "managed").strip().lower() == "external":
        print(f"External lifecycle mode selected for s3://{bucket}/{prefix}; provider lifecycle was not changed or verified.")
    else:
        print(f"Verified lifecycle for s3://{bucket}/{prefix}: current objects expire after {days - 1} days; noncurrent versions after 1 day.")


if __name__ == "__main__":
    main()
