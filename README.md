# Database Backup

Object-storage setup and migration: [deploy/object-storage.md](deploy/object-storage.md).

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
- `BACKUP_AGE_RECIPIENT`: age public key. The private identity stays separate;
  mount it read-only only when independent decryption checks or staging restore
  are enabled.
- `BACKUP_S3_URI`: non-root `s3://bucket/prefix` destination.
- `BACKUP_RETENTION_DAYS`: 2–3650 days; default 90. Current versions expire
  after one day less than the cap, and noncurrent versions after one day.
- `BACKUP_RETENTION_MIN_DAYS`, `BACKUP_RETENTION_MAX_DAYS`: optional consumer
  policy bounds within the shared 2–3650 day limits.
- `BACKUP_LIFECYCLE_RULE_ID`: optional stable lifecycle rule ID.
- `S3_ENDPOINT_URL`: optional S3-compatible endpoint.
- `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_DEFAULT_REGION`: object
  store credentials and region.
- `BACKUP_LIFECYCLE_MODE`: `managed` by default; set to `external` only when
  the object-store key cannot manage bucket lifecycle rules. External mode does
  not create, change, or verify retention rules. The operator must configure and
  verify provider-side lifecycle rules separately; otherwise uploaded backups
  remain stored until manually removed.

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
data. Use least-privilege database and object-store identities. External commands receive
allowlisted environments: `pg_dump` receives PostgreSQL settings but no AWS or other
database URL credentials, `age` receives neither database nor AWS credentials, and
`aws` receives AWS settings but no database URL credentials.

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

## Secure Login control API

The optional authenticated HTTP boundary serves Control Center status, encrypted
object history, manual backup, byte-level verification, short-lived ciphertext
downloads, and schedule/retention policy. It runs in the separate
`database_backup` service process and keeps one Uvicorn worker because its
job lock and request-failure limiter are process-local. Mount durable storage
at `/var/lib/database_backup`; it holds the SQLite policy and job journal.

Configure the existing backup variables above plus:

- `DATABASE_BACKUP_SECURE_LOGIN_API_TOKEN`: random service bearer secret of at
  least 32 characters; configure the same value as `DATABASE_BACKUP_API_TOKEN`
  in Secure Login. Keep both server-side.
- `DATABASE_BACKUP_STATE_PATH`: optional state-file override; the parent path
  must be on a durable mounted volume.
- `DATABASE_BACKUP_SUPABASE_PROJECT_REF`: the 20-character project reference
  used to list native backups and request PITR.
- `DATABASE_BACKUP_SUPABASE_MANAGEMENT_TOKEN`: least-privilege Supabase
  Management API token with `backups_read` and `backups_write` access.
- `DATABASE_BACKUP_SECURE_LOGIN_URL`: HTTPS origin of the Secure Login backend,
  used only to deliver a durable failure notification to the Head Admin.
- `DATABASE_BACKUP_AGE_IDENTITY_FILE`: read-only mounted path for the age
  private identity. Independent automatic verification decrypts each uploaded
  object and checks its PostgreSQL archive table; staging restore uses the same
  identity. Keep the file outside the image and repository.
- `DATABASE_BACKUP_STAGING_URL_<LABEL>`: server-only PostgreSQL connection URL
  to a dedicated empty staging database ending in `_restore_check`, one per
  configured database label.

Production restoration is limited to a completed Supabase-native backup with
PITR enabled. The service first creates an encrypted pre-restore backup, then
requests Supabase PITR. Supabase handles the live database operation. A 202
response and an `accepted` job status mean only that the request was accepted;
they do not prove restore completion. Scheduled and manual backup jobs remain
paused until the Head Admin separately verifies recovery, the Control Center
checks Secure Login database connectivity and migrations, and the Head Admin
records a second audited, step-up protected confirmation. Keep the maintenance
window active through these checks. Restoring a
database_backup S3 artifact into production is not exposed by this API. S3
artifacts can be restored to staging only through the Head Admin Control
Center flow and only into a configured, positively identified empty disposable
database. The existing CLI restore keeps the same empty-target guard.

The job journal shows operational failures in the Control Center and does not
count them as successful. A failed job retries an authenticated callback to
Secure Login until its durable Head Admin notification is confirmed. The
`/health` endpoint reports scheduler freshness and last successful backup for
an external uptime monitor. Configure a monitor to alert when this endpoint is
unavailable/degraded or when the last success exceeds the chosen recovery-point
objective; the monitor itself is deployment configuration.

The API retention defaults are daily 14 days, weekly 56 days and monthly 365
days. Scheduled daily ciphertexts are copied server-side to stable weekly and
monthly period keys, then each prefix receives its own verified lifecycle rule.
The old root lifecycle rule remains as a 365-day upper bound. Manual backups
remain in the daily tier. Full independent verification requires the mounted
private age identity, so a service compromise can reach that decryption key;
isolate it as a read-only runtime secret and rotate it if exposed.

## Licence

This repository is published for inspection and portfolio demonstration.
All rights reserved; reuse, modification, and redistribution require
prior written permission.

## Vertical-slice map

See [PROJECT_STRUCTURE.md](PROJECT_STRUCTURE.md) for the backup and restore user stories, fail-closed branches, boundaries, and verification evidence. Keep orchestration in `application/`, pure configuration rules in `domain/`, subprocess execution behind `ports/`, and PostgreSQL/age/S3 mechanics in `adapters/`.
