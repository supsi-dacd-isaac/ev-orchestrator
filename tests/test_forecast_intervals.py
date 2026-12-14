from datetime import timedelta

import numpy as np
import pandas as pd
import pytest

from app.services.ev_forecast.ev_total_forecaster import (
    ForecasterReg,
    ForecasterRegProb,
    ForecasterSim,
)
from app.services.ev_forecast.ev_utilities import generate_ev_timeseries
from app.services.ev_forecast.evaluation import occupancy, session_energy, series


def _sessions(starts, minutes, kwh):
    return pd.DataFrame(
        {
            "station_id": "s",
            "start_time": starts,
            "end_time_connection": starts + pd.to_timedelta(minutes, unit="min"),
            "duration_connection": np.array(minutes) / 60,
            "energy (kWh)": kwh,
        }
    )


def test_end_labelled_fractional_presence_energy_and_boundaries():
    end = pd.Timestamp("2026-12-14 14:00", tz="Europe/Brussels")
    step = pd.Timedelta("15min")
    starts = pd.DatetimeIndex([end - 2 * step, end - timedelta(minutes=6), end])
    df = _sessions(starts, [15, 6, 15], [1, 2, 3])
    grid = pd.date_range(end - step, periods=3, freq=step)
    measured = generate_ev_timeseries(df, "15min", timezone="Europe/Brussels").loc[grid]
    np.testing.assert_allclose(measured.presence, [1, 0.4, 1])
    np.testing.assert_allclose(measured.energy_consumed, [1, 2, 3])
    np.testing.assert_allclose(occupancy(df, grid[[2, 1, 1, 0]]), [1, 0.4, 0.4, 1])
    assert session_energy(df, grid[[2, 1, 1, 0]]) == [3, 2, 2, 1]
    df.loc[1, "end_time_connection"] = pd.NaT
    np.testing.assert_allclose(occupancy(df, grid), [1, 0.4, 2])
    assert session_energy(df, grid) == [1, None, None]
    assert session_energy(df.iloc[:0], grid) == [0, 0, 0]


def test_series_without_saved_energy():
    import gzip
    import json
    from types import SimpleNamespace

    run = SimpleNamespace(
        config={"job": {"freq": "15min", "horizon": 1}},
        summary={"origins": ["2026-12-14T00:00:00Z"]},
        data=gzip.compress(json.dumps({
            "actual": [0.5], "forecast": [1.0], "quantiles": {},
        }).encode()),
    )
    point, = series(run, 0)
    assert point["actual"] == 0.5 and point["forecast"] == 1.0
    assert point["energy_kWh"] is None
    assert point["estimated_energy_kWh"] is None
    assert point["energy_quantiles"] is None


@pytest.mark.parametrize("cls", [ForecasterReg, ForecasterRegProb])
def test_first_training_label_uses_previous_quarter_and_separate_live_count(cls):
    origin = pd.Timestamp("2026-02-05 13:45Z")
    starts = pd.DatetimeIndex(
        [
            origin - timedelta(days=4),
            origin + timedelta(minutes=9),
            origin + timedelta(minutes=15),
        ]
    )
    df = _sessions(starts, [15, 6, 15], [1, 2, 3])
    model = cls(df, freq="15min", horizon=2)
    X, p, e = model.format()
    assert X.loc[origin, "presence_now"] == 0
    np.testing.assert_allclose(p.loc[origin], [0.4, 1])
    np.testing.assert_allclose(e.loc[origin], [2, 3])
    signals = model._signals(df, None)
    assert signals.loc[origin + timedelta(minutes=15), "instant"] == 1
    assert signals.loc[origin + timedelta(minutes=15), "presence"] == pytest.approx(0.4)


def test_sim_counts_energy_and_fraction_before_departure(monkeypatch):
    origin = pd.Timestamp("2026-02-05 13:45Z")
    df = _sessions(pd.DatetimeIndex([origin - timedelta(days=7)]), [6], [0.8])
    model = ForecasterSim(df)

    def arrival(time_index, **_):
        if time_index == origin:
            model.state["s"]["a"] = {"remaining_time": 0.1, "remaining_energy": 0.8}

    monkeypatch.setattr(model, "sample_new_evs", arrival)
    result = model.predict(steps=2, dt_hours=0.25, power_kw=11, start_time=origin)
    assert result.index[0] == origin + timedelta(minutes=15)
    np.testing.assert_allclose(result.connected_evs, [0.4, 0])
    np.testing.assert_allclose(result.energy_delivered_kwh, [0.8, 0])
    hourly = model.predict(steps=1, dt_hours=1, power_kw=11, start_time=origin)
    np.testing.assert_allclose(hourly.connected_evs, [0.1])
    np.testing.assert_allclose(hourly.energy_delivered_kwh, [0.8])


def test_repeated_autumn_hour_has_distinct_interval_ends():
    grid = pd.date_range("2026-10-25T00:00Z", periods=8, freq="15min").tz_convert(
        "Europe/Brussels"
    )
    assert grid[0].hour == grid[4].hour == 2
    df = _sessions(pd.DatetimeIndex([grid[4] - timedelta(minutes=6)]), [6], [0.7])
    np.testing.assert_allclose(occupancy(df, grid), [0, 0, 0, 0, 0.4, 0, 0, 0])


def test_zero_energy_visit_contributes_to_simulated_occupancy():
    at = pd.Timestamp("2026-01-05 12:00Z")
    df = _sessions(pd.DatetimeIndex([at]), [6], [0])
    model = ForecasterSim(df, timezone="UTC")
    model.sample_new_evs(at, dt_hours=0.25, new_evs={"s":1})
    assert model.counts()["s"] == 1
