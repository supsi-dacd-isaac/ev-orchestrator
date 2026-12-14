"""Offline calendar covariates keyed by the site's local civil date."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import holidays
import numpy as np
import pandas as pd


def _date(value: object, field: str) -> date:
    if type(value) is date:
        return value
    if isinstance(value, str):
        try:
            day = date.fromisoformat(value)
            if day.isoformat() == value:
                return day
        except ValueError:
            pass
    raise ValueError(f"{field} must be a local date in YYYY-MM-DD format")


def _period(start: object, end: object, field: str) -> tuple[date, date]:
    first = _date(start, f"{field}.start")
    last = _date(end, f"{field}.end")
    if first > last:
        raise ValueError(f"{field}.end must be on or after {field}.start")
    return first, last


def _items(config: dict, field: str) -> list:
    items = config.get(field, [])
    if not isinstance(items, list):
        raise ValueError(f"{field} must be a list")
    return items


def _periods(config: dict, field: str) -> tuple[tuple[date, date], ...]:
    periods = []
    for position, item in enumerate(_items(config, field)):
        label = f"{field}[{position}]"
        if not isinstance(item, dict) or item.keys() != {"start", "end"}:
            raise ValueError(f"{label} must contain start and end dates")
        periods.append(_period(item["start"], item["end"], label))
    return tuple(periods)


def _optional_string(value: object, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value.strip()


def _available_from(value: object) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            pass
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("available_from must be an ISO 8601 datetime with a timezone offset")
    return value


class SiteCalendar:
    """Apply a local calendar snapshot without external calls.

    Ranges are inclusive. Naive input timestamps are site-local wall times.
    The caller selects the snapshot whose availability matches the forecast origin.
    """

    def __init__(self, config: dict | None, timezone: str):
        if config is None:
            config = {}
        if not isinstance(config, dict):
            raise ValueError("site calendar config must be a mapping")
        try:
            self.timezone = ZoneInfo(timezone)
        except (TypeError, ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError(f"Invalid site calendar timezone: {timezone!r}") from exc

        country = _optional_string(config.get("country"), "country")
        subdivision = _optional_string(config.get("subdivision"), "subdivision")
        if country is None and subdivision is not None:
            raise ValueError("subdivision requires a country")
        if country is not None:
            country = country.upper()
            supported = holidays.list_supported_countries()
            if country not in supported:
                raise ValueError(f"Unsupported public holiday country: {country!r}")
            if subdivision is not None:
                code = subdivision.upper().removeprefix(f"{country}-")
                codes = {value.upper(): value for value in supported[country]}
                if code not in codes:
                    raise ValueError(f"Unsupported public holiday subdivision {subdivision!r} for {country!r}")
                subdivision = codes[code]
        self.country = country
        self.subdivision = subdivision
        self.school_periods = _periods(config, "school_periods")
        self.school_coverage = _periods(config, "school_coverage")
        self.closed_dates = frozenset(_date(day, "closed_dates") for day in _items(config, "closed_dates"))
        self.open_dates = frozenset(_date(day, "open_dates") for day in _items(config, "open_dates"))
        if self.closed_dates & self.open_dates:
            raise ValueError("A site date cannot appear in both closed_dates and open_dates")
        self.version = _optional_string(config.get("version"), "version")
        self.available_from = _available_from(config.get("available_from"))

    def _school_holiday(self, day: date) -> float:
        if not any(start <= day <= end for start, end in self.school_coverage):
            return np.nan
        return float(any(start <= day <= end for start, end in self.school_periods))

    def features(self, index: pd.DatetimeIndex) -> pd.DataFrame:
        """Return four indicators on the original index, including unknown school dates as NaN."""
        if not isinstance(index, pd.DatetimeIndex) or index.hasnans:
            raise ValueError("Calendar features require a DatetimeIndex without NaT")
        local = index.tz_convert(self.timezone).tz_localize(None) if index.tz is not None else index
        unique_dates, positions = np.unique(local.to_numpy(dtype="datetime64[D]"), return_inverse=True)
        days = unique_dates.astype(object)
        public = (
            holidays.country_holidays(self.country, subdiv=self.subdivision, years={day.year for day in days})
            if self.country and days.size
            else {}
        )
        return pd.DataFrame(
            {
                "public_holiday": np.fromiter((day in public for day in days), dtype=np.int8)[positions],
                "school_holiday": np.fromiter(map(self._school_holiday, days), dtype=float)[positions],
                "site_closed": np.fromiter((day in self.closed_dates for day in days), dtype=np.int8)[positions],
                "site_open": np.fromiter((day in self.open_dates for day in days), dtype=np.int8)[positions],
            },
            index=index,
        )
