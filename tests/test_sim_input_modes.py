import numpy as np
import pandas as pd
import pytest

from app.services.ev_forecast.ev_total_forecaster import ForecasterSim


TIMEZONE = "Europe/Zurich"


def _sessions(starts, duration, energy):
    return pd.DataFrame({
        "station_id": "a",
        "start_time": starts,
        "end_time_connection": starts + pd.Timedelta(hours=duration),
        "duration_connection": duration,
        "energy (kWh)": energy,
    })


class _SiteCalendar:
    def __init__(self, **flags):
        self.flags = flags

    def features(self, index):
        days = index.tz_convert(TIMEZONE).tz_localize(None).normalize()
        signals = pd.DataFrame({
            field: days.isin(pd.DatetimeIndex(self.flags.get(field, [])))
            for field in ("public_holiday", "school_holiday", "site_closed", "site_open")
        }, index=index)
        unknown = days.isin(pd.DatetimeIndex(self.flags.get("unknown_school", [])))
        signals["school_holiday"] = signals["school_holiday"].astype(float).mask(unknown)
        return signals


def test_live_uses_elapsed_connection_to_condition_time_and_energy():
    starts = pd.date_range("2026-01-05 08:00", periods=12, freq="W-MON", tz=TIMEZONE)
    short = _sessions(starts, duration=2, energy=6)
    long = _sessions(starts, duration=5, energy=8)
    model = ForecasterSim(pd.concat([short, long]), rng=np.random.default_rng(1))
    origin = pd.Timestamp("2026-04-06 12:00", tz=TIMEZONE)
    settings = dict(steps=5, dt_hours=0.25, power_kw=4, start_time=origin, observed_counts={"a": 1})

    fresh = model.predict(**settings, observed_ages={"a": [0.0]})
    aged = model.predict(**settings, observed_ages={"a": [4.0]})

    assert fresh.connected_evs.to_list() == [1] * 5
    assert fresh.energy_delivered_kwh.iloc[0] == 1
    assert aged.connected_evs.to_list() == [1, 1, 1, 1, 0]
    assert aged.energy_delivered_kwh.eq(0).all()


def test_live_censors_over_age_sessions_and_tracks_unknown_stations():
    starts = pd.date_range("2026-01-05 08:00", periods=12, freq="W-MON", tz=TIMEZONE)
    model = ForecasterSim(_sessions(starts, duration=2, energy=4), rng=np.random.default_rng(2))
    origin = pd.Timestamp("2026-04-06 12:00", tz=TIMEZONE)
    forecast = model.predict(steps=5, dt_hours=0.125, start_time=origin,
                             observed_ages={"new": [10.0]})

    assert forecast.connected_evs.to_list() == [1, 1, 0, 0, 0]
    assert forecast.energy_delivered_kwh.eq(0).all()
    assert model.counts() == {"a": 0}


def test_live_respects_explicit_zero_count():
    starts = pd.date_range("2026-01-05 08:00", periods=12, freq="W-MON", tz=TIMEZONE)
    model = ForecasterSim(_sessions(starts, duration=2, energy=4), rng=np.random.default_rng(3))
    origin = pd.Timestamp("2026-04-06 12:00", tz=TIMEZONE)
    forecast = model.predict(steps=1, dt_hours=0.25, start_time=origin,
                             observed_counts={}, observed_ages={"a": [0.0]})

    assert forecast.connected_evs.iloc[0] == 0


def test_calendar_only_warms_up_overnight_from_fitted_data():
    starts = pd.date_range("2026-01-05 23:45", periods=84, freq="D", tz=TIMEZONE)
    sessions = _sessions(starts, duration=4, energy=8)
    model = ForecasterSim(sessions, rng=np.random.default_rng(4))
    origin = pd.Timestamp("2026-04-07 00:30", tz=TIMEZONE)
    model.update(origin, {"a": 3})
    initial_state = model.snapshot()
    sessions.loc[:, "duration_connection"] = 0
    settings = dict(steps=2, dt_hours=0.25, start_time=origin)
    live = model.predict(**settings, observed_counts={})
    scheduled = model.predict(**settings, input_mode="calendar_only",
                              observed_counts={"a": 10}, observed_ages={"a": [0.0] * 10})

    assert live.connected_evs.to_list() == [0, 0]
    assert scheduled.connected_evs.to_list() == [1, 1]
    assert model.snapshot() == initial_state


@pytest.mark.parametrize(("origin", "first_empty"), [
    ("2026-03-29 01:30Z", 13),
    ("2026-10-25 02:30Z", 5),
])
def test_calendar_only_warm_up_counts_elapsed_hours_through_dst(origin, first_empty):
    starts = pd.date_range("2025-12-06 23:45", periods=12, freq="W-SAT", tz=TIMEZONE)
    model = ForecasterSim(_sessions(starts, duration=6, energy=8), rng=np.random.default_rng(5))
    origin = pd.Timestamp(origin)
    forecast = model.predict(steps=16, dt_hours=0.25, start_time=origin, input_mode="calendar_only")

    assert forecast.index.equals(pd.date_range(origin + pd.Timedelta(minutes=15), periods=16, freq="15min"))
    assert forecast.connected_evs.to_list() == [1] * first_empty + [0] * (16 - first_empty)


def test_autumn_repeated_local_quarter_does_not_double_arrivals():
    starts = pd.date_range("2026-07-05 02:15", periods=12, freq="W-SUN", tz=TIMEZONE)
    model = ForecasterSim(_sessions(starts, duration=0.5, energy=1), rng=np.random.default_rng(6))
    origin = pd.Timestamp("2026-10-25 00:00Z").tz_convert(TIMEZONE)

    assert model._arrivals(origin, 2, {}) == {"a": 1}


def test_calendar_learns_separate_public_and_school_holiday_profiles():
    days = pd.date_range("2026-01-05", periods=84, freq="D", tz=TIMEZONE)
    starts = days + pd.to_timedelta(np.select([days.dayofweek == 0, days.dayofweek == 1], [8, 9], default=7), unit="h")
    calendar = _SiteCalendar(
        public_holiday=[*days[days.dayofweek == 0].strftime("%Y-%m-%d"), "2026-04-08"],
        school_holiday=[*days[days.dayofweek == 1].strftime("%Y-%m-%d"), "2026-04-09"],
        unknown_school=days[days.dayofweek == 3].strftime("%Y-%m-%d"),
    )
    model = ForecasterSim(_sessions(starts, duration=2, energy=4),
                          calendar=calendar, rng=np.random.default_rng(7))
    for day, expected_hour in [("2026-04-08", 8), ("2026-04-09", 9), ("2026-04-10", 7)]:
        origin = pd.Timestamp(day, tz=TIMEZONE)
        forecast = model.predict(steps=48, dt_hours=0.25, start_time=origin, input_mode="calendar_only")

        assert forecast.index[forecast.connected_evs.gt(0)][0].hour == expected_hour


def test_site_closure_suppresses_arrivals_and_keeps_residual_connections():
    starts = pd.date_range("2026-01-05 23:45", periods=84, freq="D", tz=TIMEZONE)
    train = _sessions(starts, duration=4, energy=8)
    model = ForecasterSim(train, rng=np.random.default_rng(8))
    origin = pd.Timestamp("2026-04-06 00:30", tz=TIMEZONE)
    closed = _SiteCalendar(site_closed=["2026-04-06"])
    open_override = _SiteCalendar(site_closed=["2026-04-06"], site_open=["2026-04-06"])
    settings = dict(steps=96, dt_hours=0.25, start_time=origin, input_mode="calendar_only")
    closed_forecast = model.predict(**settings, calendar=closed)
    open_forecast = model.predict(**settings, calendar=open_override)

    assert closed_forecast.connected_evs.iloc[0] == 1
    assert closed_forecast.connected_evs.iloc[64:].sum() == 0
    assert open_forecast.connected_evs.iloc[-1] == 1


def test_persisted_energy_is_deducted_once_before_first_interval():
    starts = pd.date_range("2026-01-05 08:00", periods=12, freq="W-MON", tz=TIMEZONE)
    model = ForecasterSim(_sessions(starts, duration=2, energy=6), rng=np.random.default_rng(1))
    when = pd.Timestamp("2026-04-06 09:00", tz=TIMEZONE)
    # Nominal charging at 4 kW for 45 minutes, then a measured 2 kW for
    # the last 15 minutes. The projected half kWh is outside the forecast.
    duration, remaining = model._sample_observed_residual("a", when, 1, 4, (.25, .5))
    assert duration == 1 and remaining == pytest.approx(2.5)
    assert model._sample_observed_residual("a", when, 1, 4, (.25, 0))[1] == 3
    assert model._sample_observed_residual("a", when, 1, 4, None)[1] == 2
