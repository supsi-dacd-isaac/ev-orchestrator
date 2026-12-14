from datetime import date, timedelta

import httpx
import pandas as pd
import pytest

from app.services.ev_forecast.site_calendar import SiteCalendar
from scripts.import_ev_school_calendar import fetch_openholidays_school_snapshot


def test_unconfigured_calendar_keeps_input_index_and_indicates_unknown_school_dates():
    index = pd.DatetimeIndex(["2026-12-25 13:00", "2026-01-01 08:00", "2026-12-25 13:00"], tz="UTC", name="issue")
    frame = SiteCalendar(None, "Europe/Brussels").features(index)

    pd.testing.assert_index_equal(frame.index, index)
    assert frame.columns.tolist() == ["public_holiday", "school_holiday", "site_closed", "site_open"]
    assert frame["school_holiday"].isna().all()
    assert (frame[["public_holiday", "site_closed", "site_open"]] == 0).all().all()
    assert all(pd.api.types.is_numeric_dtype(dtype) for dtype in frame.dtypes)
    assert SiteCalendar(None, "UTC").features(index[:0]).empty


def test_public_school_and_site_open_close_indicators_are_independent():
    calendar = SiteCalendar(
        {
            "country": "be",
            "subdivision": "Flemish",
            "school_periods": [{"start": "2026-07-20", "end": "2026-07-22"}],
            "school_coverage": [{"start": "2026-07-19", "end": "2026-07-21"}],
            "closed_dates": [date(2026, 7, 20)],
            "open_dates": ["2026-07-21"],
        },
        "Europe/Brussels",
    )

    frame = calendar.features(pd.date_range("2026-07-19", periods=4, freq="D", tz="Europe/Brussels"))

    assert frame["public_holiday"].tolist() == [0, 0, 1, 0]
    assert frame["site_closed"].tolist() == [0, 1, 0, 0]
    assert frame["site_open"].tolist() == [0, 0, 1, 0]
    assert frame["school_holiday"].iloc[:3].tolist() == [0, 1, 1]
    assert pd.isna(frame["school_holiday"].iloc[3])


def test_site_dates_use_dst_aware_midnight_boundaries_and_repeated_hours():
    calendar = SiteCalendar({"closed_dates": ["2026-03-29", "2026-10-25"]}, "Europe/Brussels")
    index = pd.DatetimeIndex(
        ["2026-03-28 22:59", "2026-03-28 23:00", "2026-03-29 21:59", "2026-03-29 22:00",
         "2026-10-25 00:30", "2026-10-25 01:30"], tz="UTC"
    )

    result = calendar.features(index)

    assert result["site_closed"].tolist() == [0, 1, 1, 0, 1, 1]
    pd.testing.assert_index_equal(result.index, index)


@pytest.mark.parametrize(
    ("config", "timezone", "message"),
    [
        ({"country": "ZZ"}, "UTC", "country"),
        ({"country": "BE", "subdivision": "invalid"}, "UTC", "subdivision"),
        ({"subdivision": "TI"}, "UTC", "requires a country"),
        ({"closed_dates": ["2026-01-01T10:00:00"]}, "UTC", "local date"),
        ({"school_coverage": [{"start": "2026-01-02", "end": "2026-01-01"}]}, "UTC", "on or after"),
        ({"school_periods": "2026-01-02"}, "UTC", "list"),
        ({"available_from": "2026-01-01T10:00:00"}, "UTC", "timezone offset"),
        ({"open_dates": ["2026-01-01"], "closed_dates": ["2026-01-01"]}, "UTC", "both"),
        ({}, "invalid", "timezone"),
    ],
)
def test_calendar_validates_config(config, timezone, message):
    with pytest.raises(ValueError, match=message):
        SiteCalendar(config, timezone)


def _mock_openholidays(request):
    assert request.url.params.get("countryIsoCode") == "BE"
    if request.url.path == "/Groups":
        return httpx.Response(200, json=[{"code": "BE-NL"}, {"code": "BE-FR"}])
    assert request.url.params.get("groupCode") == "BE-NL"
    if request.url.path == "/Statistics/SchoolHolidays":
        return httpx.Response(200, json={"oldestStartDate": "2019-12-23", "youngestStartDate": "2029-07-01"})
    assert request.url.path == "/SchoolHolidays"
    assert request.url.params.get("validFrom") == "2025-07-08"
    assert request.url.params.get("validTo") == "2025-09-01"
    return httpx.Response(200, json=[{"startDate": "2025-07-01", "endDate": "2025-08-31"}])


def test_school_import_preserves_scope_provenance_and_coverage_without_live_inference():
    with httpx.Client(transport=httpx.MockTransport(_mock_openholidays)) as client:
        config = fetch_openholidays_school_snapshot(
            country="BE", group="BE-NL", start="2025-07-08", end="2025-09-01", version="flanders-2025", client=client
        )

    assert config["school_source"]["query"]["groupCode"] == "BE-NL"
    assert config["school_coverage"] == [{"start": "2025-07-08", "end": "2025-09-01"}]
    assert config["school_periods"] == [{"start": "2025-07-08", "end": "2025-08-31"}]
    calendar = SiteCalendar(config, "Europe/Brussels")
    assert calendar.version == "flanders-2025"
    assert calendar.available_from.utcoffset() == timedelta(0)
    days = pd.DatetimeIndex(["2025-07-07", "2025-07-08", "2025-08-31", "2025-09-01", "2025-09-02"])
    result = calendar.features(days)["school_holiday"]
    assert result.iloc[1:4].tolist() == [1, 1, 0]
    assert result.iloc[[0, 4]].isna().all()


def test_school_import_rejects_ambiguous_group_or_unavailable_history():
    with httpx.Client(transport=httpx.MockTransport(_mock_openholidays)) as client:
        with pytest.raises(ValueError, match="Select an OpenHolidays school group"):
            fetch_openholidays_school_snapshot(
                country="BE", start="2025-07-08", end="2025-09-01", version="v1", client=client
            )
        with pytest.raises(ValueError, match="before the first stored holiday"):
            fetch_openholidays_school_snapshot(
                country="BE", group="BE-NL", start="2019-12-22", end="2020-01-02", version="v1", client=client
            )
