"""Dates shown to users use Moscow time and Russian month names."""

from datetime import UTC, datetime, timedelta, timezone

from starlette.datastructures import MultiDict
from wtforms import Form

from src.modules.admin.fields import MoscowDateTimeField
from src.utils import format_moscow_datetime


def test_moscow_dates_accept_naive_utc_and_aware_values() -> None:
    assert format_moscow_datetime(datetime(2026, 2, 21, 7, 21)) == "21 фев 2026 10:21"
    assert format_moscow_datetime(datetime(2026, 2, 20, 23, 30, tzinfo=UTC)) == "21 фев 2026 02:30"
    assert format_moscow_datetime("2026-02-21T12:21:00+05:00") == "21 фев 2026 10:21"
    assert (
        format_moscow_datetime(datetime(2026, 2, 21, 12, 21, tzinfo=timezone(timedelta(hours=5))))
        == "21 фев 2026 10:21"
    )


def test_moscow_dates_handle_missing_or_invalid_values() -> None:
    assert format_moscow_datetime(None) == "Unknown"
    assert format_moscow_datetime("invalid") == "Unknown"


def test_admin_datetime_field_round_trip_and_validation() -> None:
    class SampleForm(Form):
        date = MoscowDateTimeField()

    original = datetime(2026, 2, 21, 7, 21)
    form = SampleForm(data={"date": original})
    assert form.date._value() == "21 фев 2026 10:21"
    form = SampleForm(MultiDict({"date": "21 фев 2026 10:21"}))
    assert form.validate()
    assert form.date.data == original
    invalid = SampleForm(MultiDict({"date": "21 фев 2026 25:21"}))
    assert not invalid.validate()
    assert invalid.date.errors
