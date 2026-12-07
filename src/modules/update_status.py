"""Calculate the most recent known package update and its age."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta


@dataclass(frozen=True)
class UpdateStatus:
    updated_at: datetime | None
    source: str | None
    stale: bool


def update_status(
    manual: datetime | None,
    automatic: str | None,
    warning_days: int,
    *,
    now: datetime | None = None,
) -> UpdateStatus:
    values: list[tuple[datetime, str]] = []
    if manual is not None:
        values.append(
            (
                manual.replace(tzinfo=UTC) if manual.tzinfo is None else manual.astimezone(UTC),
                "Manual",
            )
        )
    if automatic:
        try:
            value = datetime.fromisoformat(automatic)
        except ValueError:
            pass
        else:
            values.append(
                (
                    value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC),
                    "Automatic",
                )
            )
    if not values:
        return UpdateStatus(None, None, False)
    updated_at, source = max(values, key=lambda item: item[0])
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    return UpdateStatus(updated_at, source, current - updated_at > timedelta(days=warning_days))
