# Database Backup

Project structure, layer ownership, and ordered vertical slices: [PROJECT_STRUCTURE.md](PROJECT_STRUCTURE.md).

Reusable production tooling for PostgreSQL database backups to an S3-compatible
object store. It creates custom-format `pg_dump` archives, encrypts them with
`age`, uploads ciphertext with a SHA-256 metadata value, then reads the object
metadata and size back from S3 before reporting success. It also configures and
verifies prefix-scoped lifecycle retention for current and noncurrent versions.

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

## Restore verification

Use `deploy/restore-check.sh` only with a newly created disposable PostgreSQL
database whose name ends in `_restore_check` (for example,
`registry_restore_check`). The script requires typed confirmation before
calling the restore adapter. The adapter decrypts into a private temporary
directory, creates a mode-0600 `PGPASSFILE` when URL credentials are supplied,
removes the password from the `pg_restore` command URL, and removes inherited
`PGPASSWORD` and `RESTORE_CHECK_DATABASE_URL` from the child process
environment. It rejects target database names without the required suffix.
The suffix and typed confirmation are guardrails, not proof that a database is
disposable. Before decrypting or restoring, the adapter connects with `psql`
and refuses the operation unless the target has no user-created relations,
functions, types, or non-default schemas. This preflight does not establish
that the database is safe to overwrite in every operational context; operators
must still create and positively identify a dedicated disposable target.
The database name must come from the URL path; a `dbname` query parameter is
rejected so it cannot override the name checked by the restore safeguard.

## Runtime and security

The deployment container runs `deploy/scheduler.py` and backup commands as the
unprivileged `postgres` account. The scheduler runs daily at 03:00 UTC in the
same process environment, avoiding cron's reduced environment and the need to
write database or AWS credentials into a crontab. Local secrets, encryption identity files,
generated dumps, and backup artifacts are excluded by `.gitignore`. Never
commit real credentials, private age identities, database dumps, or customer
data. Use least-privilege database and object-store identities. External commands receive allowlisted environments: `pg_dump` receives PostgreSQL settings but no AWS or other database URL credentials, `age` receives neither database nor AWS credentials, and `aws` receives AWS settings but no database URL credentials.

After uploading, the backup adapter compares S3 `head-object` ContentLength
and SHA-256 user metadata with the local encrypted artifact. A missing or
mismatched value fails the backup run. This verifies the stored object metadata
and size, not an independent download-and-decrypt of the remote object.

GitHub Actions runs the unit suite plus a real PostgreSQL 18 + age dump/encrypt/
decrypt/restore round-trip on pushes and pull requests, then audits Python
dependencies. The integration test uses a simulated S3 command boundary; it
does not verify a live S3-compatible provider, scheduled container operation,
or application-specific recovery semantics.

## Install and run in the reusable workspace

From the workspace root, install with `uv sync --project database_backup`.
After all database, age, S3, and AWS variables above are configured, run one
configured backup pass with
`PYTHONPATH=. uv run --project database_backup python -m database_backup.application.backup_databases`.
The scheduled container uses `deploy/entrypoint.sh`.

## Licence

This repository is published for inspection and portfolio demonstration.
All rights are reserved; reuse, modification, and redistribution require
prior written permission.

## Vertical-slice map

See [PROJECT_STRUCTURE.md](PROJECT_STRUCTURE.md) for the backup and restore user stories, fail-closed branches, boundaries, and verification evidence. Keep orchestration in `application/`, pure configuration rules in `domain/`, subprocess execution behind `ports/`, and PostgreSQL/age/S3 mechanics in `adapters/`.
