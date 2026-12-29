ARG POSTGRES_CLIENT_VERSION=18
FROM postgres:${POSTGRES_CLIENT_VERSION}-alpine

USER root
RUN apk add --no-cache age aws-cli python3 py3-pip \
    && python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir 'fastapi>=0.115,<0.160' 'uvicorn>=0.30,<0.40'

COPY __init__.py api.py backup_service.py backup_databases.py s3_retention.py /opt/database_backup/
COPY adapters /opt/database_backup/adapters
COPY application /opt/database_backup/application
COPY domain /opt/database_backup/domain
COPY ports /opt/database_backup/ports
COPY deploy/entrypoint.sh /usr/local/bin/database-backup-entrypoint
COPY deploy/restore-check.sh /usr/local/bin/database-restore-check

ENV PYTHONPATH=/opt
ENV PATH=/opt/venv/bin:$PATH
RUN mkdir -p /var/lib/database_backup \
    && chown postgres:postgres /var/lib/database_backup \
    && chmod 0755 /usr/local/bin/database-backup-entrypoint /usr/local/bin/database-restore-check \
    && chown -R postgres:postgres /opt/database_backup

USER postgres
EXPOSE 8000
CMD ["/usr/local/bin/database-backup-entrypoint"]
