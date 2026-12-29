"""Supabase Management API adapter for native backup listing and PITR restore."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class SupabaseBackupUnavailable(RuntimeError):
    """Raised when Supabase backup management is unconfigured or unavailable."""


def _management_configuration() -> tuple[str, str]:
    project_ref = os.environ.get("DATABASE_BACKUP_SUPABASE_PROJECT_REF", "").strip()
    token = os.environ.get("DATABASE_BACKUP_SUPABASE_MANAGEMENT_TOKEN", "").strip()
    if not re.fullmatch(r"[a-z0-9]{20}", project_ref) or len(token) < 32:
        raise SupabaseBackupUnavailable("Supabase backup management is not configured")
    return project_ref, token


def _management_request(path: str, *, body: dict[str, object] | None = None) -> dict[str, object]:
    project_ref, token = _management_configuration()
    request = Request(
        f"https://api.supabase.com/v1/projects/{project_ref}{path}",
        data=None if body is None else json.dumps(body).encode("utf-8"),
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json",
                 **({"Content-Type": "application/json"} if body is not None else {})},
        method="GET" if body is None else "POST",
    )
    try:
        with urlopen(request, timeout=20) as response:
            result = json.loads(response.read(1_048_577))
    except (HTTPError, URLError, TimeoutError, ValueError) as error:
        raise SupabaseBackupUnavailable("Supabase backup management request failed") from error
    if not isinstance(result, dict):
        raise SupabaseBackupUnavailable("Supabase backup management returned an invalid response")
    return result


def list_supabase_backups() -> dict[str, object]:
    """Return bounded metadata for native backups and current PITR availability."""
    response = _management_request("/database/backups")
    backups = response.get("backups", [])
    if not isinstance(backups, list):
        raise SupabaseBackupUnavailable("Supabase backup history is invalid")
    safe_backups: list[dict[str, object]] = []
    for item in backups[:200]:
        if not isinstance(item, dict):
            continue
        safe_backups.append({
            "id": str(item.get("id", "")),
            "status": str(item.get("status", "unknown"))[:32],
            "inserted_at": str(item.get("inserted_at", ""))[:64],
            "is_physical_backup": bool(item.get("is_physical_backup")),
        })
    return {"backups": safe_backups, "pitr_enabled": bool(response.get("pitr_enabled")),
            "region": str(response.get("region", ""))[:80]}


def restore_supabase_backup(backup_id: str) -> dict[str, object]:
    """Restore a selected completed native backup through Supabase PITR."""
    if not re.fullmatch(r"[0-9]{1,32}", backup_id):
        raise ValueError("A valid Supabase backup identifier is required")
    catalog = list_supabase_backups()
    if not catalog["pitr_enabled"]:
        raise SupabaseBackupUnavailable("Supabase Point-in-Time Recovery is not enabled")
    selected = next((item for item in catalog["backups"] if item["id"] == backup_id), None)
    if not selected or selected["status"].upper() != "COMPLETED":
        raise ValueError("The selected backup is unavailable or incomplete")
    try:
        inserted_at = datetime.fromisoformat(str(selected["inserted_at"]).replace("Z", "+00:00"))
        restore_at = int(inserted_at.astimezone(timezone.utc).timestamp())
    except (ValueError, OverflowError) as error:
        raise ValueError("The selected backup has no valid restore timestamp") from error
    _management_request(
        "/database/backups/restore-pitr",
        body={"recovery_time_target_unix": restore_at},
    )
    return {"accepted": True, "backup_id": backup_id, "recovery_time_target_unix": restore_at}
