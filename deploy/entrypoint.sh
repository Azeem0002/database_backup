#!/bin/sh
set -eu

export PYTHONPATH=/opt
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

# Validate the bucket retention policy before starting the scheduler.
python3 -m database_backup.adapters.s3_retention

# dcron reads this per-user crontab; the container runs as postgres, not root.
printf '0 3 * * * python3 -m database_backup.application.backup_databases\n' > /etc/crontabs/postgres
exec crond -f -l 2
