# Database Backup — Project Structure and Vertical Slices

## Product and scope

- **Product outcome:** Create encrypted PostgreSQL database backups in S3-compatible storage and configure version-aware retention in managed mode; support an explicit externally managed lifecycle mode for restricted provider keys; provide an operator restore-check script for disposable databases.
- **Primary users/consumers:** Product deployments that supply databases, credentials, retention policy, and schedule; operators performing recovery drills.
- **Current boundaries:** Python package functions, configured backup CLI/container entry point, and `deploy/restore-check.sh`.
- **Persistence and state:** PostgreSQL is read by `pg_dump`; encrypted backup artifacts and S3 lifecycle configuration are stored in S3-compatible object storage. Temporary plaintext is held in a private temporary directory and removed after the run.
- **Status and evidence:** Dump/encrypt/upload and lifecycle behavior have focused fake-command tests. GitHub Actions runs a real PostgreSQL 18 + age backup/restore round trip with a simulated S3 command boundary. Live S3-compatible storage, container scheduling, and application-level recovery still require deployment verification.

## Architecture and ownership

The package follows the project capability layout: `domain/` owns domain contracts and pure validation, `application/` owns use cases, `ports/` defines external boundaries, and `adapters/` implements provider, persistence, and runtime integrations. The package root is intentionally minimal; supported operations live in their domain, application, port, and adapter modules.


```text
consumer selects databases/policy -> backup_databases.run_configured_backups
    -> validate every URL/configuration
    -> verify and apply prefix-scoped S3 retention
    -> backup_service.backup_postgresql_database
         ├-> pg_dump -> age encryption -> AWS CLI upload of ciphertext
         └-> private temporary workspace cleanup
operator restore check -> age decrypt -> pg_restore to disposable PostgreSQL
```

Consumers own database selection and credentials, retention bounds, schedule, restore target, and application-specific recovery checks. `domain/validation.py` owns pure database-name and PostgreSQL-URL constraints. `application/backup_databases.py` validates deployment configuration and runs retention setup before backup commands. `adapters/backup_service.py` owns one PostgreSQL dump/encrypt/upload operation. `adapters/s3_retention.py` owns S3-prefix parsing, retention configuration, and version/Object Lock/lifecycle verification. `deploy/restore-check.sh` requires explicit disposable-target confirmation and delegates to `adapters/restore_service.py`. The project does not own product schemas or application restore validation.

## User-facing vertical slices

Slices describe operator/consumer outcomes. CORE ends after an encrypted backup can be produced. RELEASE includes a restore check, because a backup is operationally useful only when recovery can be exercised. Actual live restore remains deployment-gated.

### 1. Produce encrypted database backups

- **Priority rank:** 1 of 2 (high).
- **Outcome:** A configured run uploads encrypted dumps for the selected PostgreSQL databases under a non-root S3 prefix.
- **Boundary/contract:** `application/backup_databases.py::run_configured_backups` and `adapters/backup_service.py::backup_postgresql_database`.
- **Entry point and path:** deployment environment -> `application/backup_databases.py::run_configured_backups` -> validate names/URLs/retention -> `adapters/s3_retention.py::configure_backup_lifecycle` -> `adapters/backup_service.py::backup_postgresql_database` -> `pg_dump` -> `age` -> AWS CLI upload -> list of uploaded keys.
- **Guard/failure:** Every configured database URL is validated as a direct PostgreSQL URL before lifecycle changes or dumps. Retention verification precedes all dump operations. Only encrypted output is uploaded; its SHA-256 digest is attached as object metadata, then verified with S3 ContentLength after upload. Missing or mismatched remote metadata fails the run. Child process failures stop the run and temporary plaintext is removed. Each subprocess receives an allowlisted environment: PostgreSQL credentials are not passed to `age` or AWS CLI, AWS credentials are not passed to `pg_dump` or `age`, and unrelated database URLs are not shared with child processes. PGPASSFILE fields reject line breaks before any external command runs.
- **Evidence:** `tests/test_backup_contracts.py::test_backup_upload_dumps_encrypts_uploads_and_verifies_ciphertext` and `test_backup_fails_when_uploaded_artifact_integrity_cannot_be_verified`, `test_backup_runner_validates_every_database_url_before_retention_changes`, and `test_lifecycle_configuration_fails_closed_and_applies_scoped_rule`.
- **Status:** `implemented`; live tools, object store, and database are environment-gated.

> **CORE CHECKPOINT — after slice 1.** A selected database can be dumped, encrypted, uploaded, and governed by verified prefix retention.

### 2. Restore a backup for recovery verification

- **Priority rank:** 2 of 2 (high).
- **Outcome:** An operator decrypts a selected backup and restores it into a disposable PostgreSQL database for consumer-specific verification.
- **Boundary/contract:** `deploy/restore-check.sh` (operator interface) and `adapters/restore_service.py::restore_encrypted_backup` (restore adapter).
- **Entry point and path:** operator environment -> typed `RESTORE-TO-DISPOSABLE-DATABASE` confirmation -> `adapters/restore_service.py::restore_encrypted_backup` -> `age --decrypt` -> private temporary workspace -> password-free `pg_restore` DSN plus mode-0600 `PGPASSFILE` -> consumer checks expected data.
- **Guard/failure:** Script requires `BACKUP_FILE`, `AGE_IDENTITY_FILE`, and `RESTORE_CHECK_DATABASE_URL`; the adapter rejects database names without the `_restore_check` suffix and rejects query-string `dbname` overrides, moves URL passwords into a private `PGPASSFILE`, strips credentials from the `pg_restore` argument, and removes inherited credential variables from its child environment. The adapter additionally runs a read-only psql preflight and refuses to proceed unless the target has no user-created relations, functions, types, or non-default schemas. The suffix, typed confirmation, and empty-catalog check are guardrails, not proof of operational disposability; the operator must still positively identify a dedicated target.
- **Evidence:** `tests/test_restore_service.py` verifies suffix and database override rejection, empty-target preflight ordering, nonempty-target rejection, password-free DSN arguments, and mode-0600 `PGPASSFILE`. `tests/test_postgres_restore_integration.py` exercises real PostgreSQL/age dump, encryption, decryption, restore, and restored-row verification in CI.
- **Status:** `implemented` as a script; live restore is deployment-gated.

> **RELEASE CHECKPOINT — after slice 2.** Backups can be exercised through a disposable restore workflow; consumer data correctness and hosted recovery time still require a real restore drill.

## Project tree

```text
database_backup/
├── __init__.py                 Public configured-backup use case
├── __main__.py                  CLI/module entry point
├── domain/                      Backup contracts and validation
├── application/                 Configured backup runner / module entry point
├── ports/                       Command runner boundary
├── adapters/                    PostgreSQL dump, encryption, S3 retention, restore adapter
├── deploy/                      Container, UTC scheduler, and restore-check scripts
├── tests/                       Unit, contract, scheduler, and restore integration tests
├── deploy/                      Container, UTC scheduler, and restore-check scripts
├── pyproject.toml
└── uv.lock
```

## Branched operator flow

```text
Configured backup run
  ├─ any URL, label, recipient, prefix, or retention rule invalid -> stop before dump
  └─ all configuration valid
       ├─ S3 versioning/lifecycle unsafe or unverifiable -> fail closed
       └─ retention verified -> dump -> encrypt -> upload ciphertext
            ├─ size/digest metadata mismatch -> report failure; clean plaintext
            └─ metadata and size match -> report uploaded artifact

Restore check
  ├─ confirmation, suffix, credentials, or URL invalid -> reject
  └─ disposable target preflight
       ├─ target contains user objects -> reject before decrypt/restore
       └─ target empty -> decrypt privately -> restore -> operator validates data
```

## Backend requirements by slice

The backup library is a command-oriented backend capability. It owns no HTTP API, application database, users, access roles, or product audit log. Its durable output is encrypted object storage plus the configured retention rules. PostgreSQL credentials, encryption keys, object-store credentials, schedules, and application-level recovery decisions belong to the consuming deployment. The test boundary covers external command contracts and, in CI, a real local PostgreSQL/age round trip; live object storage and production recovery remain deployment checks.

## Integrations and operations

- **PostgreSQL:** Configure `BACKUP_DATABASE_NAMES` and one `DATABASE_BACKUP_URL_<LABEL>` for each safe label. URLs must be direct `postgres://` or `postgresql://` URLs with host and database path. Use a least-privilege backup identity.
- **Encryption:** Set `BACKUP_AGE_RECIPIENT` to the public recipient. Keep the private age identity separately/offline; it is required only for restore.
- **S3-compatible storage:** Set `BACKUP_S3_URI` to a bucket plus non-empty prefix. Configure AWS credentials/region and optional `S3_ENDPOINT_URL`. Managed mode verifies versioning and Object Lock, applies prefix lifecycle rules, and preserves unrelated rules. Set `BACKUP_LIFECYCLE_MODE=external` only when the provider key cannot manage lifecycle rules; this skips all provider lifecycle changes and verification, so the operator must configure and verify retention separately.
- **Retention:** `BACKUP_RETENTION_DAYS` defaults to 90 and is bounded to 2–3650 days; optional `BACKUP_RETENTION_MIN_DAYS` and `BACKUP_RETENTION_MAX_DAYS` constrain consumer policy.
- **Runtime:** `deploy/entrypoint.sh`, `deploy/Dockerfile`, and `deploy/scheduler.py` provide the container path. The scheduler runs daily at 03:00 UTC in the unprivileged process and inherits the configured environment without writing secrets to cron files. Monitoring remains deployment-owned; this code does not prove a scheduled run has completed.
- **Recovery:** Run the restore script only against a newly created database ending in `_restore_check`, then perform product-specific record checks. The adapter isolates URL passwords in a private `PGPASSFILE`. The name suffix is not a substitute for operator verification. No restore RTO/capacity claim is established without a live drill.

## Study order

1. `README.md` and public exports in `__init__.py`.
2. Trace `application/backup_databases.py::run_configured_backups` through validation and retention-before-dump ordering.
3. Trace `adapters/backup_service.py::backup_postgresql_database` from credentials to encrypted upload and temp cleanup.
4. Read `adapters/s3_retention.py` and `tests/test_backup_contracts.py` for failure paths.
5. Review `deploy/restore-check.sh` and `adapters/restore_service.py`, then run a real disposable restore drill in the target environment.
6. Review `deploy/scheduler.py` and its UTC boundary tests before deploying the container.

## Verification checklist

| Claim | Owning code symbol or config | Evidence/test | State or gap |
| --- | --- | --- | --- |
| Database labels are safe and unique | `application/backup_databases.py::configured_database_names` | `tests/test_backup_contracts.py::test_database_name_list_is_validated_and_unique` | Locally verified |
| PostgreSQL URLs are checked before external side effects | `adapters/backup_service.py::validate_postgresql_database_url`, `application/backup_databases.py::run_configured_backups` | `tests/test_backup_contracts.py::test_backup_rejects_non_postgresql_urls_before_running_commands`, `test_backup_runner_validates_every_database_url_before_retention_changes` | Locally verified |
| Only encrypted dump content is uploaded and remote object metadata/size match the local ciphertext | `adapters/backup_service.py::backup_postgresql_database`, `_sha256_file` | `tests/test_backup_contracts.py::test_backup_upload_dumps_encrypts_uploads_and_verifies_ciphertext`, `test_backup_fails_when_uploaded_artifact_integrity_cannot_be_verified` | Fake AWS CLI verified; live S3/download/decrypt gated |
| Retention changes preserve other rules and fail closed | `adapters/s3_retention.py::configure_backup_lifecycle`, `merge_lifecycle_rule` | `tests/test_backup_contracts.py::test_lifecycle_configuration_fails_closed_and_applies_scoped_rule`, `test_lifecycle_update_preserves_other_bucket_rules` | Fake AWS CLI verified; live S3 gated |
| Restore credentials stay out of process arguments and nonempty targets are refused before decrypt/restore | `adapters/restore_service.py::restore_encrypted_backup`, `_verify_empty_restore_target` | `tests/test_restore_service.py` | Unit preflight tests plus real PostgreSQL/age round-trip in CI; S3 remains simulated |

## Automated verification

- `.github/workflows/quality-security.yml` installs locked dependencies, checks deployment shell syntax, runs the test suite, and audits installed dependencies on pushes, pull requests, and weekly.
- CI provisions PostgreSQL 18 and installs `age`/PostgreSQL client tools to run the real restore round-trip; the S3 command boundary remains simulated. `pip-audit` checks installed Python dependencies. Live S3-compatible storage and container scheduling remain deployment-gated.

## Evidence and maintenance

- Keep deployment environment names aligned with `application/backup_databases.py`, `adapters/s3_retention.py`, and `README.md`.
- Update focused tests and this map when URL formats, encryption, upload, lifecycle, or recovery behavior changes.
- Distinguish fake-command coverage from live provider/database/object-store evidence.
- Never describe a successful upload as a verified recovery until the encrypted artifact has been restored and checked.
