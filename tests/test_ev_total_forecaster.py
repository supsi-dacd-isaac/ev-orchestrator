"""Exercise both pilot forecast modes with their real runtime dependencies."""

import numpy as np
import pandas as pd

from app.services.ev_forecast.ev_total_forecaster import ForecasterReg, ForecasterSim


def _sessions():
    starts = pd.date_range("2026-05-01", periods=48, freq="4h", tz="UTC")
    return pd.DataFrame({
        "station_id": "station-1",
        "start_time": starts,
        "end_time_connection": starts + pd.Timedelta(hours=2),
        "duration_connection": 2.0,
        "energy (kWh)": 7.0 + np.arange(len(starts)) % 4,
    })


def test_sim_forecasts_one_day():
    model = ForecasterSim(_sessions(), rng=np.random.default_rng(7))
    start = pd.Timestamp("2026-05-09", tz="UTC")
    result = model.predict(steps=96, dt_hours=0.25, start_time=start)

    assert result.index.equals(pd.date_range(start, periods=96, freq="15min"))
    assert np.isfinite(result[["connected_evs", "energy_delivered_kwh"]]).all().all()


def test_reg_trains_and_forecasts_one_day():
    model = ForecasterReg(
        _sessions(), freq="15min", horizon=96, lgb_params={"n_estimators": 2, "n_jobs": 1}
    )
    model.train()
    features, _, _ = model.format(inference=True)
    result = model.predict(features.tail(1))

    expected = pd.date_range(features.index[-1] + pd.Timedelta("15min"), periods=96, freq="15min")
    assert pd.DatetimeIndex(result["time"]).equals(expected)
    assert np.isfinite(result[["presence", "energy_consumed"]]).all().all()
