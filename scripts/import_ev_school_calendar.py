"""Capture a school calendar snapshot for an explicitly selected OpenHolidays territory."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, date, datetime

import httpx

from app.services.ev_forecast.site_calendar import _optional_string, _period, _date


_BASE_URL = "https://openholidaysapi.org"


def fetch_openholidays_school_snapshot(
    *,
    country: str,
    start: str | date,
    end: str | date,
    version: str,
    subdivision: str | None = None,
    group: str | None = None,
    client: httpx.Client | None = None,
) -> dict:
    """Fetch a JSON-ready snapshot for a source interval verified by the operator.

    The source's statistics bound the dates of stored holidays. They cannot
    verify that the schedule is complete between those dates. The selected
    interval is recorded as coverage, including days without holidays.
    """
    start, end = _period(start, end, "school_coverage")
    if not isinstance(country, str) or len(country) != 2 or not country.isascii() or not country.isalpha():
        raise ValueError("country must be a two-letter ISO country code")
    country = country.upper()
    version = _optional_string(version, "version")
    if version is None:
        raise ValueError("version is required for a school calendar snapshot")
    subdivision = _optional_string(subdivision, "subdivision")
    group = _optional_string(group, "group")
    territory = {"countryIsoCode": country}
    if subdivision:
        territory["subdivisionCode"] = subdivision
    http_get = httpx.get if client is None else client.get

    def get(path: str, params: dict):
        response = http_get(f"{_BASE_URL}/{path}", params=params, headers={"Accept": "application/json"}, timeout=30.0)
        return response.raise_for_status().json()

    groups = get("Groups", territory)
    if not isinstance(groups, list) or any(not isinstance(item, dict) or "code" not in item for item in groups):
        raise ValueError("Invalid groups response from OpenHolidays API")
    group_codes = [item["code"] for item in groups]
    if groups and group is None:
        raise ValueError(f"Select an OpenHolidays school group from {', '.join(group_codes)}")
    if group is not None:
        if group not in group_codes:
            raise ValueError(f"Unknown OpenHolidays school group {group!r} for the selected territory")
        territory["groupCode"] = group
    if not subdivision and not group and get("Subdivisions", territory):
        raise ValueError("Select an OpenHolidays school subdivision for the country")

    stats = get("Statistics/SchoolHolidays", territory)
    if not isinstance(stats, dict):
        raise ValueError("Invalid school calendar statistics response from OpenHolidays API")
    first_start = _date(stats.get("oldestStartDate"), "oldestStartDate")
    last_start = _date(stats.get("youngestStartDate"), "youngestStartDate")
    if first_start == date.min or last_start < first_start:
        raise ValueError("OpenHolidays has no school holidays for the selected territory")
    if start < first_start:
        raise ValueError(f"School coverage begins before the first stored holiday on {first_start}")

    def fetch_periods(first: date, last: date) -> list[tuple[date, date]]:
        query = {**territory, "validFrom": first.isoformat(), "validTo": last.isoformat()}
        payload = get("SchoolHolidays", query)
        if not isinstance(payload, list) or any(not isinstance(item, dict) for item in payload):
            raise ValueError("Invalid school holidays response from OpenHolidays API")
        return [_period(item.get("startDate"), item.get("endDate"), "school holiday") for item in payload]

    if end > last_start:
        latest_holidays = fetch_periods(last_start, last_start)
        latest_end = max((last for _, last in latest_holidays), default=last_start)
        if end > latest_end:
            raise ValueError(f"School coverage ends after the last stored school holiday on {latest_end}")

    periods = {
        (max(first, start), min(last, end))
        for first, last in fetch_periods(start, end)
        if first <= end and last >= start
    }
    retrieved_at = datetime.now(UTC).isoformat()
    return {
        "country": country,
        "version": version,
        "available_from": retrieved_at,
        "school_periods": [{"start": first.isoformat(), "end": last.isoformat()} for first, last in sorted(periods)],
        "school_coverage": [{"start": start.isoformat(), "end": end.isoformat()}],
        "school_source": {
            "provider": "OpenHolidays API",
            "endpoint": f"{_BASE_URL}/SchoolHolidays",
            "license": "ODbL-1.0",
            "query": {**territory, "validFrom": start.isoformat(), "validTo": end.isoformat()},
            "retrieved_at": retrieved_at,
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--country", required=True, help="Two-letter country code")
    parser.add_argument("--subdivision", help="OpenHolidays school subdivision code")
    parser.add_argument("--group", help="OpenHolidays school group code, such as BE-NL for the Flemish community")
    parser.add_argument("--start", required=True, help="First verified date of school calendar coverage, YYYY-MM-DD")
    parser.add_argument("--end", required=True, help="Last verified date of school calendar coverage, YYYY-MM-DD")
    parser.add_argument("--version", required=True, help="Identifier for the captured snapshot")
    args = parser.parse_args()
    try:
        snapshot = fetch_openholidays_school_snapshot(**vars(args))
    except (httpx.HTTPError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(snapshot, indent=2))


if __name__ == "__main__":
    main()
