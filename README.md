# Database Backup 25

This directory contains the complete `database_backup_25` monolith, copied without splitting its source modules. It includes the configured multi-database runner, encrypted PostgreSQL backup function, prefix-scoped S3 retention functions, and the original package initializer.

Copy this directory as a package into another project. Install the Python dependencies listed by the consuming project and provide `pg_dump`, `age`, and `aws` on PATH. Import the functions from `backup_databases`, `backup_service`, or `s3_retention`; the source `__init__.py` intentionally exports no functions. Configuration and CLI behavior are defined in `backup_databases.py`.
