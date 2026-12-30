"""Run configured database backups through the shared backup contract.

Analogy: A shift supervisor reads the nightly schedule (BACKUP_DATABASE_NAMES),
looks up each database's credentials (DATABASE_BACKUP_URL_<LABEL>), confirms the
warehouse retention labels are correct (lifecycle verification), then dispatches
one courier per database to dump, encrypt, and upload. If any credential is
missing or the retention check fails, the whole shift stops before any dump runs.

Layer diagram:
    backup_databases.py (configured database loop)
    ├── configured_database_names() [parse + validate BACKUP_DATABASE_NAMES]
    ├── run_configured_backups() [retention first, then per-database backup]
    │   ├── configured_retention_days() [from s3_retention]
    │   ├── configure_backup_lifecycle() [from s3_retention]
    │   └── backup_postgresql_database() [from backup_service]
    └── environment variables:
        ├── BACKUP_DATABASE_NAMES [comma-separated safe labels]
        ├── DATABASE_BACKUP_URL_<LABEL> [per-database PostgreSQL URL]
        ├── BACKUP_AGE_RECIPIENT [age public key]
        ├── BACKUP_S3_URI [s3://bucket/prefix]
        ├── BACKUP_RETENTION_DAYS [2-3650, default 90]
        ├── BACKUP_RETENTION_MIN_DAYS / BACKUP_RETENTION_MAX_DAYS [consumer bounds]
        ├── BACKUP_LIFECYCLE_RULE_ID [stable lifecycle rule ID]
        └── S3_ENDPOINT_URL [optional S3-compatible endpoint]

Flow diagram (run_configured_backups):
    run_configured_backups()
    -> read BACKUP_S3_URI, BACKUP_AGE_RECIPIENT, BACKUP_DATABASE_NAMES
    -> configured_database_names() [validated unique label list]
    -> for each name: resolve DATABASE_BACKUP_URL_<LABEL> [fail if missing]
    -> configured_retention_days() [shared bounds + consumer min/max]
    -> configure_backup_lifecycle(backup_uri, retention_days) [fail closed if unsafe]
    -> for each name: backup_postgresql_database(...) [dump -> encrypt -> upload]
    -> print uploaded key per database
    -> return list of uploaded S3 keys

Branched conditional flow (configured_database_names):
    configured_database_names(raw_names)
    ├─► split on ",", strip whitespace, drop empties
    │   ├─► no names → ValueError("BACKUP_DATABASE_NAMES must list one or more safe database names")
    │   ├─► any name fails [A-Za-z0-9_-]{1,80} → ValueError
    │   └─► duplicates → ValueError("BACKUP_DATABASE_NAMES cannot repeat a database")
    └─► return unique name list

Branched conditional flow (run_configured_backups):
    run_configured_backups()
    ├─► BACKUP_AGE_RECIPIENT empty → ValueError("BACKUP_AGE_RECIPIENT must contain an age public recipient")
    ├─► any DATABASE_BACKUP_URL_<LABEL> missing → ValueError("<VAR> must contain the direct PostgreSQL backup URL")
    ├─► configure_backup_lifecycle fails → BackupConfigurationError propagates (retention not verified, no dumps run)
    └─► per-database backup_postgresql_database failure → exception propagates (run stops)

This module exposes one public contract: run_configured_backups() -> list[str]
returns the uploaded S3 keys. Retention is always verified before any backup runs
(fail closed ordering).
"""

from __future__ import annotations

import os  # Reads all backup configuration from environment variables.
from ..adapters.backup_service import (  # PostgreSQL dump/encrypt/upload contract.
    backup_postgresql_database,  # Dumps one database, encrypts with age, uploads ciphertext only; returns the S3 key.
)
from ..adapters.s3_retention import (  # Prefix-scoped retention setup shared by database backups.
    configure_backup_lifecycle,  # Verifies versioning/Object Lock, applies the scoped lifecycle rule, then verifies it.
    configured_retention_days,  # Validates shared 2-3650 day retention bounds plus optional consumer min/max bounds.
)
from ..domain.validation import is_safe_database_name, validate_postgresql_database_url


def configured_database_names(raw_names: str) -> list[str]:
    """Parse a unique comma-separated list of safe database backup names."""
    # Split on commas, strip whitespace, and drop empty entries.
    names = [name.strip() for name in raw_names.split(",") if name.strip()]
    # Require at least one name and that every name matches the safe label pattern.
    if not names or any(not is_safe_database_name(name) for name in names):
        raise ValueError("BACKUP_DATABASE_NAMES must list one or more safe database names")
    # Duplicates would cause the same database to be backed up twice in one run.
    if len(names) != len(set(names)):
        raise ValueError("BACKUP_DATABASE_NAMES cannot repeat a database")
    return names


# =============================================================================
# LIVE VERTICAL SLICES — ordered by PROJECT_STRUCTURE.md priority
# Shared validation and retention helpers are defined above. Start with
# run_configured_backups, then follow the documented restore verification flow.
# =============================================================================
def run_configured_backups(*, retention_days: int | None = None) -> list[str]:
    """Apply retention first, then back up every configured database."""
    # Read all required configuration from the deployment environment.
    backup_uri = os.environ.get("BACKUP_S3_URI", "")
    recipient = os.environ.get("BACKUP_AGE_RECIPIENT", "")
    if not recipient.strip():
        raise ValueError("BACKUP_AGE_RECIPIENT must contain an age public recipient")
    names = configured_database_names(os.environ.get("BACKUP_DATABASE_NAMES", ""))
    database_urls: dict[str, str] = {}
    for name in names:
        # Map each safe label to its direct PostgreSQL backup URL env var.
        variable = f"DATABASE_BACKUP_URL_{name.upper().replace('-', '_')}"
        database_urls[name] = os.environ.get(variable, "")
        try:
            validate_postgresql_database_url(database_urls[name])
        except ValueError as error:
            # The validator emits fixed, credential-free reasons. Include the
            # environment-variable name so operators can identify the bad setting.
            raise ValueError(f"{variable}: {error}") from error
    # Retention must pass verification before any dump runs (fail closed ordering).
    tiered_job = retention_days is not None
    if retention_days is None:
        retention_days = configured_retention_days(os.environ.get("BACKUP_RETENTION_DAYS", "90"))
    else:
        retention_days = configured_retention_days(str(retention_days))
    endpoint_url = os.environ.get("S3_ENDPOINT_URL") or None
    # API-driven jobs write into the daily tier; direct CLI calls keep the legacy root prefix.
    lifecycle_uri = f"{backup_uri.rstrip('/')}/daily" if tiered_job else backup_uri
    lifecycle_rule_id = os.environ.get("BACKUP_LIFECYCLE_RULE_ID", "database-backup-retention")
    if tiered_job:
        lifecycle_rule_id += "-daily"
    configure_backup_lifecycle(
        lifecycle_uri,
        retention_days,
        endpoint_url=endpoint_url,
        rule_id=lifecycle_rule_id,
    )

    if tiered_job:
        backup_uri = lifecycle_uri

    uploaded: list[str] = []
    for name in names:
        # Dump, encrypt, and upload one database; only ciphertext reaches S3.
        key = backup_postgresql_database(
            name,
            database_urls[name],
            backup_uri,
            recipient,
            endpoint_url=endpoint_url,
        )
        uploaded.append(key)
        print(f"Uploaded encrypted {name} backup: {key}")
    return uploaded


if __name__ == "__main__":
    run_configured_backups()
