#!/bin/sh
# =============================================================================
# LIVE VERTICAL SLICE 2 — Restore a backup for recovery verification
# Operator-only disposable restore; see PROJECT_STRUCTURE.md for its safety path.
# =============================================================================
set -eu

: "${BACKUP_FILE:?Set BACKUP_FILE to an encrypted .dump.age backup}"
: "${AGE_IDENTITY_FILE:?Set AGE_IDENTITY_FILE to the separately stored private age identity}"
: "${RESTORE_CHECK_DATABASE_URL:?Set this to a new disposable PostgreSQL database ending in _restore_check}"

printf 'This restores the selected backup into a disposable *_restore_check database. Type RESTORE-TO-DISPOSABLE-DATABASE to continue: '
read -r confirmation
[ "$confirmation" = "RESTORE-TO-DISPOSABLE-DATABASE" ] || { echo "Restore check cancelled." >&2; exit 2; }

# The application adapter decrypts the backup and uses a private PGPASSFILE.
# It rejects database names without the explicit disposable-target suffix.
SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
PROJECT_PARENT="$(dirname "$(dirname "$SCRIPT_DIR")")"
PYTHONPATH="${PYTHONPATH:+$PYTHONPATH:}$PROJECT_PARENT" exec python3 -m database_backup.adapters.restore_service
