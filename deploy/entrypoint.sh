#!/bin/sh
set -eu

export PYTHONPATH=/opt
export PATH="/opt/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

# The dedicated database_backup service hosts its authenticated control API and
# policy-driven scheduler; it is deployed separately from Secure Login.
exec /opt/venv/bin/python -m uvicorn database_backup.api:app --host 0.0.0.0 --port "${PORT:-8000}" --workers 1
