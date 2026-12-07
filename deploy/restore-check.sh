#!/bin/sh
# =============================================================================
# LIVE VERTICAL SLICE 2 — Restore a backup for recovery verification
# Operator-only disposable restore; see PROJECT_STRUCTURE.md for its safety path.
# =============================================================================
set -eu

: "${BACKUP_FILE:?Set BACKUP_FILE to an encrypted .dump.age backup}"
: "${AGE_IDENTITY_FILE:?Set AGE_IDENTITY_FILE to the separately stored private age identity}"
: "${RESTORE_CHECK_DATABASE_URL:?Set this to a new disposable PostgreSQL database, never production}"

printf 'This will restore the selected backup into RESTORE_CHECK_DATABASE_URL. Type RESTORE-TO-DISPOSABLE-DATABASE to continue: '
read -r confirmation
[ "$confirmation" = "RESTORE-TO-DISPOSABLE-DATABASE" ] || { echo "Restore check cancelled." >&2; exit 2; }

umask 077
dump="$(mktemp /tmp/database-restore-check-XXXXXX.dump)"
trap 'rm -f "$dump"' EXIT HUP INT TERM
age --decrypt --identity "$AGE_IDENTITY_FILE" --output "$dump" "$BACKUP_FILE"
pg_restore --dbname "$RESTORE_CHECK_DATABASE_URL" --no-owner --exit-on-error "$dump"
echo "Restore completed. Verify application-specific tables and expected records in the disposable database."
