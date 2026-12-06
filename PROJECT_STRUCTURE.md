# EduReg Standalone Database Backup Structure

## Purpose

Reusable, standalone PostgreSQL backup and S3 retention functions copied from
`project_rm/database_backup_25`. This package exposes single-database backup
and prefix-scoped lifecycle operations. Database selection and scheduling
remain with each consumer.

## Architecture

```text
consumer
  -> usosa.db_backup.backup_postgresql_database
     -> infrastructure/backup_service.py
        -> validate PostgreSQL URL
        -> pg_dump -> age encryption -> S3-compatible upload

consumer
  -> usosa.db_backup.configure_backup_lifecycle
     -> infrastructure/s3_retention.py
        -> validate prefix and retention policy
        -> check versioning and Object Lock
        -> merge lifecycle rule -> read back and verify
```

## Layers

- `__init__.py`: standalone public function exports.
- `infrastructure/backup_service.py`: PostgreSQL dump, local temporary files,
  age encryption, and encrypted upload.
- `infrastructure/s3_retention.py`: S3 lifecycle policy checks and AWS CLI
  calls.

The source's `backup_databases.py` runner and source CLI `main()` are shared
configuration/scheduling boundaries, so they are not included in this
standalone function port. `validate_postgresql_database_url`,
`BackupConfigurationError`, and `_aws_s3api_args` are included as direct
dependencies of the selected standalone functions.

## Standalone functions ported

- `backup_postgresql_database`
- `parse_s3_prefix`
- `lifecycle_rule`
- `configured_retention_days`
- `merge_lifecycle_rule`
- `configure_backup_lifecycle`

The source-marked function signatures and bodies are preserved. Imports and
module locations follow EduReg's package structure.
