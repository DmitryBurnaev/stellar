"""Admin fields for entering dates in the same time zone used in the UI."""

import datetime
import re
from typing import Any

from wtforms import DateTimeField, widgets

from src.utils import MOSCOW, RUSSIAN_MONTHS, format_moscow_datetime


class MoscowDateTimeField(DateTimeField):
    """Display Moscow time and convert submitted values back to naive UTC."""

    widget = widgets.TextInput()

    def _value(self) -> str:
        if self.raw_data:
            return " ".join(self.raw_data)
        return format_moscow_datetime(self.data) if self.data else ""

    def process_formdata(self, valuelist: Any) -> None:
        if not valuelist or not valuelist[0].strip():
            self.data = None
            return
        match = re.fullmatch(
            r"(\d{1,2})\s+([а-яА-Я]+)\s+(\d{4})\s+(\d{1,2}):(\d{2})", valuelist[0].strip()
        )
        try:
            if match is None:
                raise ValueError
            day, month, year, hour, minute = match.groups()
            local = datetime.datetime(
                int(year),
                RUSSIAN_MONTHS.index(month.lower()) + 1,
                int(day),
                int(hour),
                int(minute),
                tzinfo=MOSCOW,
            )
            self.data = local.astimezone(datetime.UTC).replace(tzinfo=None)
        except ValueError as exc:
            self.data = None
            raise ValueError("Use Moscow time, for example: 21 фев 2026 10:21") from exc
