#!/bin/sh
set -eu

export PYTHONPATH=/opt
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

# Validate storage retention before starting the unprivileged scheduler.
python3 -m database_backup.adapters.s3_retention

# The scheduler runs in this process and inherits the container's configured
# environment; no privileged cron daemon or secret-bearing crontab is needed.
exec python3 /opt/database_backup/deploy/scheduler.py
