"""Server package-update freshness."""

from datetime import UTC, datetime, timedelta

from src.modules.update_status import update_status


def test_update_status_uses_latest_manual_or_automatic_time() -> None:
    now = datetime(2026, 12, 6, 12, tzinfo=UTC)
    manual = (now - timedelta(days=40)).replace(tzinfo=None)
    automatic = (now - timedelta(days=4)).isoformat()
    result = update_status(manual, automatic, 30, now=now)
    assert result.updated_at == now - timedelta(days=4)
    assert result.source == "Automatic"
    assert not result.stale
    result = update_status(manual, (now - timedelta(days=60)).isoformat(), 30, now=now)
    assert result.source == "Manual" and result.stale


def test_update_status_boundary_and_unknown() -> None:
    now = datetime(2026, 12, 6, 12, tzinfo=UTC)
    assert not update_status(now - timedelta(days=30), None, 30, now=now).stale
    assert update_status(now - timedelta(days=30, seconds=1), None, 30, now=now).stale
    unknown = update_status(None, "bad date", 30, now=now)
    assert unknown.updated_at is None and not unknown.stale
