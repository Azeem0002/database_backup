"""Pure validation for database-backup identifiers and PostgreSQL URLs."""

from urllib.parse import parse_qsl, urlsplit
import re


_DATABASE_NAME_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,80}")


def is_safe_database_name(value: str) -> bool:
    return _DATABASE_NAME_PATTERN.fullmatch(value) is not None


def validate_database_name(value: str) -> str:
    if not is_safe_database_name(value):
        raise ValueError("Database backup name must use letters, numbers, hyphens, or underscores")
    return value


# SECURITY TYPE: secret-bearing connection-string validation and command-injection reduction.
def validate_postgresql_database_url(database_url: str):
    """Parse and validate a direct PostgreSQL URL accepted by pg_dump."""
    try:
        parsed = urlsplit(database_url)
        _ = parsed.port
    except ValueError as error:
        raise ValueError("A valid direct PostgreSQL URL is required") from error
    if parsed.scheme not in {"postgres", "postgresql"} or not parsed.hostname or not parsed.path.strip("/"):
        raise ValueError("A direct PostgreSQL URL with a host and database name is required")
    if parsed.password is not None and not parsed.username:
        raise ValueError("A PostgreSQL URL password requires a username")
    query_parameters = parse_qsl(parsed.query, keep_blank_values=True)
    if parsed.fragment or any(key.casefold() == "password" for key, _ in query_parameters):
        raise ValueError("PostgreSQL URL fragments and query-string passwords are not accepted")
    if any(key.casefold() == "dbname" for key, _ in query_parameters):
        raise ValueError("PostgreSQL URL query parameters cannot override the database name")
    return parsed
