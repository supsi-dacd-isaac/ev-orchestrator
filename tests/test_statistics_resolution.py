"""Profile width is a training input, independent of emission and output cadence."""
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import MagicMock
from uuid import uuid4

import numpy as np
import pandas as pd
import pytest

from app.services.ev_forecast import celery_pipeline as pipeline
from app.services.ev_forecast.ev_total_forecaster import ForecasterReg, ForecasterRegProb, ForecasterSim
from app.services.ev_forecast.forecast_manifest import ForecastJob
from app.services.ev_forecast.input_modes import frozen_profile, validate_options
from app.services.ev_forecast.site_calendar import SiteCalendar

TZ = "Europe/Brussels"


def sessions():
    starts = pd.date_range("2026-01-05 08:00", periods=10, freq="W-MON", tz=TZ)
    starts = starts.append(starts + pd.Timedelta("45min"))
    return pd.DataFrame({
        "station_id": "a", "start_time": starts, "end_time_connection": starts + pd.Timedelta("2h"),
        "duration_connection": 2., "energy (kWh)": 7.,
    })


@pytest.mark.parametrize("width", [15, 30, 60, 120])
@pytest.mark.parametrize("calendar", [None, SiteCalendar({"country": "BE"}, TZ)])
def test_sim_samples_whole_bins_once_and_preserves_arrivals(width, calendar):
    model = ForecasterSim(sessions(), timezone=TZ, calendar=calendar, rng=np.random.default_rng(42),
                          statistics_resolution_minutes=width)
    start = pd.Timestamp("2026-03-16 08:00", tz=TZ)
    pool, _ = model.connection_dists["a"][0, False]
    assert pool.shape == (10, 1440 // width)
    if calendar:
        assert model.calendar_profiles["a"][0].shape[1] == 1440 // width
    pairs = model.session_dists["a", 0, 480 // width]
    assert len(pairs) == (10 if width < 60 else 20)
    for _ in range(10):
        cache = {}
        counts = [model._arrivals(start + i * pd.Timedelta("15min"), .25, cache)["a"] for i in range(8)]
        assert sum(counts) == 2
        if width == 15:
            assert counts == [1, 0, 0, 1, 0, 0, 0, 0]
        if width == 30:
            assert sum(counts[:2]) == sum(counts[2:4]) == 1
        if width == 60:
            assert sum(counts[:4]) == 2
        assert model._arrivals(start, 2., cache)["a"] == 2
        assert sum(model._arrivals(start + i * pd.Timedelta("5min"), 1/12, cache)["a"]
                   for i in range(24)) == 2
    for mode in ("live", "calendar_only"):
        result = model.predict(steps=96, dt_hours=.25, start_time=start, input_mode=mode)
        assert result.index.equals(pd.date_range(start + pd.Timedelta(minutes=15), periods=96, freq="15min"))


def test_sim_two_hour_profile_skips_missing_spring_hour():
    model = ForecasterSim(sessions(), timezone=TZ, statistics_resolution_minutes=120)
    counts = np.zeros(12, dtype=int)
    counts[1] = 12
    profile = model._quarter_profile(counts, pd.Timestamp("2026-03-29 12:00", tz=TZ))
    assert profile[12:16].sum() == 12 and profile.sum() == 12


@pytest.mark.parametrize("width", [15, 30, 60, 120])
def test_reg_profiles_use_local_bin_and_never_read_past_issue(width):
    idx = pd.date_range("2026-03-01", "2026-04-09", tz=TZ, freq="15min")
    history = pd.Series(idx.hour * 4 + idx.minute / 15, index=idx)
    at = pd.Timestamp("2026-04-06 08:15", tz=TZ)
    history.loc[history.index > at] = 10000
    issue = pd.DatetimeIndex([at] * 2)
    target = pd.DatetimeIndex([at + pd.Timedelta("15min"), at + pd.Timedelta("24h")])
    full = ForecasterReg._calendar_features(issue, target, history, width)
    known = ForecasterReg._calendar_features(issue, target, history.loc[:at], width)
    for k in full:
        np.testing.assert_equal(full[k], known[k])
    expected = {15: 34, 30: 34.5, 60: 33.5, 120: 35.5}[width]
    for k in ("presence_week_ago", "presence_day_ago", "weekday_mean_5", "weekday_median_20"):
        assert full[k][0] == expected
    assert frozen_profile(issue, target, history, width)[0] == expected
    if width > 15:
        assert np.isnan(full["presence_day_ago"][1])


@pytest.mark.parametrize("kind", ["sim", "reg", "reg_prob"])
def test_change_invalidates_saved_model_and_default_reuses_it(kind, tmp_path, monkeypatch):
    for invalid in (0, 10, 45, 90, "auto", "60", None):
        with pytest.raises(ValueError, match="statistics_resolution_minutes"):
            validate_options(kind, {"statistics_resolution_minutes": invalid}, TZ)
    job = ForecastJob("test", uuid4(), True, 15, "test.pkl", kind, freq="15min", horizon=96,
                      sim_dt_hours=.25, sim_steps=96, timezone=TZ)
    monkeypatch.setattr(pipeline, "forecast_artifacts_dir", lambda: tmp_path)
    monkeypatch.setattr(pipeline, "charging_sessions_to_forecast_df", lambda *a, **kw: sessions())
    fits = []
    def record_fit(self, *a, **kw):
        fits.append(self.statistics_resolution_minutes)
        return self
    for cls in (ForecasterReg, ForecasterRegProb):
        monkeypatch.setattr(cls, "train", record_fit)
    for opts, expected, trained in [({}, 15, True), ({"statistics_resolution_minutes": 15}, 15, False),
                                     ({"statistics_resolution_minutes": 60}, 60, True),
                                     ({"statistics_resolution_minutes": 60}, 60, False)]:
        model, meta = pipeline._ensure_model(MagicMock(), replace(job, options=opts), as_of=datetime.now(timezone.utc))
        assert meta["artifact_trained"] is trained
        assert model.statistics_resolution_minutes == expected
    if kind != "sim":
        assert fits == [15, 60]
        assert model.delta == pd.Timedelta("15min") and model.horizon == 96
