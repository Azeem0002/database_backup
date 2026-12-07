ARG POSTGRES_CLIENT_VERSION=17
FROM postgres:${POSTGRES_CLIENT_VERSION}-alpine

USER root
RUN apk add --no-cache age aws-cli dcron python3 \
    && mkdir -p /etc/crontabs \
    && touch /etc/crontabs/postgres \
    && chown postgres:postgres /etc/crontabs/postgres \
    && chmod 0600 /etc/crontabs/postgres

COPY usosa/database_backup /opt/database_backup
COPY usosa/database_backup/deploy/entrypoint.sh /usr/local/bin/database-backup-entrypoint
COPY usosa/database_backup/deploy/restore-check.sh /usr/local/bin/database-restore-check

ENV PYTHONPATH=/opt
RUN chmod 0755 /usr/local/bin/database-backup-entrypoint /usr/local/bin/database-restore-check \
    && chown -R postgres:postgres /opt/database_backup

USER postgres
CMD ["/usr/local/bin/database-backup-entrypoint"]
