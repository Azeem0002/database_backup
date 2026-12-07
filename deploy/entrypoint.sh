#!/bin/sh
set -eu

python3 -m database_backup.adapters.s3_retention
printf '0 3 * * * python3 -m database_backup.application.backup_databases\n' > /etc/crontabs/root
exec crond -f -l 2
