# Database Backup

Project structure, layer ownership, and ordered vertical slices: [PROJECT_STRUCTURE.md](PROJECT_STRUCTURE.md).

Reusable production tooling for PostgreSQL database backups to an S3-compatible
object store. It creates custom-format `pg_dump` archives, encrypts them with
`age`, uploads ciphertext, and configures/verifies prefix-scoped S3 lifecycle
retention for current and noncurrent object versions.

Consumers own which databases to back up, database access credentials, retention
period, schedule, bucket/prefix, and any application-specific restore checks.
The shared project owns the common backup mechanics and fail-closed object-store
retention setup. `backup_manager_22` remains the local directory/ZIP/TAR.GZ
backup tool; its purpose and restore format are different.

## Container configuration

- `BACKUP_DATABASE_NAMES`: comma-separated safe labels, for example
  `registry,secure-login`.
- `DATABASE_BACKUP_URL_<LABEL>`: direct `postgres://` or `postgresql://`
  URL for each label, with hyphens changed to underscores and the label
  uppercased. URLs require a host and database path. If authentication is
  embedded, put the password in URL userinfo so the runner can move it into a
  mode-0600 `PGPASSFILE`; password query parameters and URL fragments are
  rejected to keep credentials out of the `pg_dump` command line.
- `BACKUP_AGE_RECIPIENT`: age public key. Keep the private identity offline.
- `BACKUP_S3_URI`: non-root `s3://bucket/prefix` destination.
- `BACKUP_RETENTION_DAYS`: 2–3650 days; default 90. Current versions expire
  after one day less than the cap, and noncurrent versions after one day.
- `BACKUP_RETENTION_MIN_DAYS`, `BACKUP_RETENTION_MAX_DAYS`: optional consumer
  policy bounds within the shared 2–3650 day limits.
- `BACKUP_LIFECYCLE_RULE_ID`: optional stable lifecycle rule ID.
- `S3_ENDPOINT_URL`: optional S3-compatible endpoint.
- `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_DEFAULT_REGION`: object
  store credentials and region.

The runner validates every configured database URL before changing lifecycle
configuration, then verifies retention at startup and before every scheduled backup.
It exits on missing versioning, unsafe Object Lock defaults, lifecycle read or
write errors, or failed verification. Unrelated lifecycle rules are preserved.
Use `deploy/restore-check.sh` to restore a selected backup only into an
explicitly disposable PostgreSQL database after typed confirmation.


## Install and run in the reusable workspace

From the workspace root, install with `uv sync --project database_backup`. After all database, age, S3, and AWS variables above are configured, run one configured backup pass with `PYTHONPATH=. uv run --project database_backup python -m database_backup.application.backup_databases`. The command validates required configuration before external operations. The scheduled container uses `deploy/entrypoint.sh`.
