from datetime import datetime, timezone

import pytest

from database_backup.deploy.scheduler import next_run_at


def test_scheduler_uses_next_three_am_utc_boundary():
    before = datetime(2026, 12, 7, 2, 30, tzinfo=timezone.utc)
    exact = datetime(2026, 12, 7, 3, 0, tzinfo=timezone.utc)
    after = datetime(2026, 12, 7, 3, 1, tzinfo=timezone.utc)

    assert next_run_at(before) == datetime(2026, 12, 7, 3, 0, tzinfo=timezone.utc)
    assert next_run_at(exact) == datetime(2026, 12, 8, 3, 0, tzinfo=timezone.utc)
    assert next_run_at(after) == datetime(2026, 12, 8, 3, 0, tzinfo=timezone.utc)


def test_scheduler_rejects_naive_datetime():
    with pytest.raises(ValueError, match="timezone-aware"):
        next_run_at(datetime(2026, 12, 7, 2, 30))
