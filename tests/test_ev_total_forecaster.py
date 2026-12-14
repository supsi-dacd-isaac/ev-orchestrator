"""Exercise pilot forecasts with their real runtime dependencies."""

import pickle
from unittest.mock import MagicMock
from uuid import uuid4

import numpy as np
import pandas as pd
import pytest

from app.services.ev_forecast import celery_pipeline as pipeline
from app.services.ev_forecast import ev_total_forecaster as forecaster
from app.services.ev_forecast.ev_total_forecaster import ForecasterReg, ForecasterRegProb, ForecasterSim
from app.services.ev_forecast.forecast_manifest import ForecastJob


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

    assert result.index.equals(pd.date_range(start + pd.Timedelta(minutes=15), periods=96, freq="15min"))
    assert np.isfinite(result[["connected_evs", "energy_delivered_kwh"]]).all().all()


def test_sim_preserves_quarter_hour_arrivals_and_thins_partial_slots():
    model = ForecasterSim(_sessions(), rng=np.random.default_rng(42), timezone="Europe/Brussels")
    # Each training day has exactly one arrival at local 02:00 (00:00 UTC).
    when = pd.Timestamp("2026-05-09", tz="UTC")
    assert model._arrivals(model._local_time(when), 0.25, {})["station-1"] == 1
    assert model._arrivals(model._local_time(when) + pd.Timedelta("15min"), 0.25, {})["station-1"] == 0
    counts = [model._arrivals(model._local_time(when), 0.125, {})["station-1"] for _ in range(1000)]
    assert 0.44 < np.mean(counts) < 0.56
    assert max(counts) == 1


def _calendar_sessions():
    mornings = pd.date_range("2026-01-05 08:15", periods=12, freq="W-MON", tz="Europe/Brussels")
    starts = mornings.append(mornings + pd.Timedelta("1d"))
    return pd.DataFrame({
        "station_id": "a", "start_time": starts,
        "end_time_connection": starts + pd.Timedelta("2h"),
        "duration_connection": 2., "energy (kWh)": np.repeat([4., 8.], 12),
    })


def test_sim_local_calendar_and_duration_pairs():
    model = ForecasterSim(_calendar_sessions(), timezone="Europe/Brussels", rng=np.random.default_rng(8))
    monday = pd.Timestamp("2026-03-23 07:15Z")
    for offset, energy in [(0, 4.), (1, 8.), (2, None), (5, None), (6, None)]:
        at = monday + pd.Timedelta(days=offset)
        model.reset()
        added = model.sample_new_evs(at, dt_hours=0.25)["a"]
        if energy is None:
            assert not added
        else:
            assert model.state["a"][added[0]]["remaining_energy"] == energy
    # An origin on Sunday must use Monday's calendar after midnight.
    pred = model.predict(steps=42, dt_hours=0.25, start_time=monday - pd.Timedelta("10h"))
    assert pred.connected_evs.iloc[:40].sum() == 0
    assert pred.connected_evs.iloc[40] == 1


def test_sim_counts_silent_days_and_pools_sparse_weekdays():
    df = _calendar_sessions().iloc[[0, 2]].copy()
    model = ForecasterSim(df, timezone="Europe/Brussels")
    weekdays, cdf = model.connection_dists["a"][0, False]
    assert weekdays.shape == (11, 96)
    assert weekdays[:, 33].sum() == 2 and weekdays[1:10].sum() == 0
    assert cdf[-1] == 1 and np.diff(cdf)[-1] > cdf[0]
    assert not model.connection_dists["a"][5, False][0].any()


def test_sim_separates_standard_and_summer_time():
    winter = _calendar_sessions()
    summer = winter.copy()
    for col in ["start_time", "end_time_connection"]:
        summer[col] = winter[col] + pd.Timedelta(weeks=24)
    model = ForecasterSim(pd.concat([winter, summer], ignore_index=True), timezone="Europe/Brussels")
    for dst, slot in [(False, 33), (True, 37)]:
        pool, _ = model.connection_dists["a"][0, dst]
        assert pool[:, slot].sum() == pool.sum() == 12


def test_sim_capacity_uses_actual_connection_times():
    sessions = _sessions().iloc[:2].copy()
    sessions.loc[1, "start_time"] = sessions.loc[0, "start_time"] + pd.Timedelta("4min")
    sessions.loc[0, "end_time_connection"] = sessions.loc[0, "start_time"] + pd.Timedelta("3min")
    assert ForecasterSim(sessions).station_capacities == {"station-1": 1}
    sessions.loc[0, "end_time_connection"] = sessions.loc[1, "start_time"] + pd.Timedelta("1s")
    assert ForecasterSim(sessions).station_capacities == {"station-1": 2}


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


@pytest.mark.parametrize("threads", [1, 3])
def test_reg_prob_refits_the_same_full_history_as_reg(monkeypatch, threads):
    monkeypatch.setattr(ForecasterReg, "MAX_TRAIN_PAIRS", 500)
    sessions = _sessions()
    options = dict(
        freq="1h", horizon=8, timezone="Europe/Brussels",
        lgb_params={"n_estimators": 4, "n_jobs": threads},
    )
    reg = ForecasterReg(sessions, **options).train()
    prob = ForecasterRegProb(sessions, **options).train()
    X, _, _, history = reg.format(inference=True, with_history=True)
    expected = reg.predict(X.tail(3), history=history)
    actual = prob.predict_pdf(X.tail(3), history=history)
    pd.testing.assert_frame_equal(actual[expected.columns], expected, check_exact=True)
    for target in ("model_presence", "model_energy"):
        params = getattr(prob, target).booster_.params
        assert params["deterministic"] and params["force_col_wise"]
        reference = getattr(reg, target).booster_.model_to_string()
        assert getattr(prob, target).booster_.model_to_string() == reference


def test_reg_prob_backtest_is_causal_and_calibrates_every_origin_once(monkeypatch):
    sessions = _sessions()
    # Span both the last fitted interval end and the first holdout issue.
    sessions.loc[37, "end_time_connection"] = sessions.loc[37, "start_time"] + pd.Timedelta("7h")
    sessions.loc[37, "duration_connection"] = 7.0
    model = ForecasterRegProb(
        sessions, freq="1h", horizon=5, timezone="Europe/Brussels", quantiles=[0.5],
    )
    X, presence, energy = model.format()
    split = int(len(X) * 0.8)
    blocks, fits = [], []

    def record_fit(self, design, labels, sample_weight):
        fits.append(labels)
        return self

    def predict_block(self, block, history):
        issue = block.index[0]
        stop = X.index.get_loc(issue) - model.horizon
        # The last training label precedes this block's first issue.
        np.testing.assert_array_equal(fits[-2], presence.iloc[:stop].to_numpy().ravel())
        active = sessions[(sessions.start_time < issue) & (sessions.end_time_connection > issue)]
        cutoff = issue if active.empty else active.start_time.min()
        known = np.column_stack([
            X.index[:stop] + lead * model.delta <= cutoff
            for lead in range(1, model.horizon + 1)
        ])
        np.testing.assert_array_equal(fits[-1], energy.iloc[:stop].to_numpy()[known])
        assert history.index[-1] == block.index[-1]
        blocks.append(block.index)
        prediction = np.full((len(block), model.horizon), len(blocks))
        return prediction, -prediction

    monkeypatch.setattr(forecaster.lgb.LGBMRegressor, "fit", record_fit)
    monkeypatch.setattr(ForecasterRegProb, "_predictions", predict_block)
    model.train()
    assert len(blocks) > 1 and len(fits) == 2 * (len(blocks) + 1)
    assert len(fits[1]) < len(fits[0])  # A session crosses the first boundary.
    assert blocks[0].append(blocks[1:]).equals(X.index[split:])
    predictions = np.repeat(np.arange(1, len(blocks) + 1), [len(b) for b in blocks])[:, None]
    for labels, predicted, table in (
        (presence, predictions, model.error_quantiles_presence),
        (energy, -predictions, model.error_quantiles_energy),
    ):
        errors = labels.iloc[split:].to_numpy() - predicted
        for hour in range(24):
            expected = np.median(errors[X.index[split:].hour == hour], axis=0)
            np.testing.assert_allclose(table[hour, :, 0], expected)


def test_reg_prob_short_history_uses_one_available_calibration_origin():
    model = ForecasterRegProb(
        _sessions().iloc[:8], freq="1h", horizon=2, cal_fraction=0.01,
        lgb_params={"n_estimators": 1, "n_jobs": 1},
    ).train()
    for table in (model.error_quantiles_presence, model.error_quantiles_energy):
        assert np.isfinite(table).all()
        np.testing.assert_array_equal(table[0], table[23])


@pytest.mark.parametrize("cls", [ForecasterReg, ForecasterRegProb])
def test_shared_models_and_calendar_across_dst(cls):
    model = cls(
        _sessions(), timezone="Europe/Brussels",
        lgb_params={"n_estimators": 2, "n_jobs": 1},
    ).train()
    assert not hasattr(model, "models_presence")
    for booster in (model.model_presence, model.model_energy):
        assert "step" in booster.feature_name_ and "target_hour" in booster.feature_name_
        assert {"weekday_mean_5", "weekday_median_20", "target_dst",
                "presence_day_ago", "presence_week_ago"} <= set(booster.feature_name_)
    origin = pd.Timestamp("2026-10-25T00:45:00Z")
    X, _, _ = model.format(inference=True, as_of=origin)
    assert len(X) == 1 and X.index[0] == origin
    assert X.hour.iloc[0] == 2.75 and X.presence_now.iloc[0] == 0
    design = model._design(X, np.array([0, 0]), np.array([1, 96]))
    assert design.target_hour.tolist() == [2.0, 1.75]
    assert design.target_dst.tolist() == [0, 0]
    assert design.step.tolist() == [1, 96]
    X2 = pd.concat([X, X.shift(freq="1h")])
    result = model.predict(X2)
    assert len(result) == 192
    assert result.time.iloc[0] == origin + pd.Timedelta("15min")
    assert result.time.iloc[-1] == origin + pd.Timedelta("25h")
    if cls is ForecasterRegProb:
        pdf = model.predict_pdf(X2)
        np.testing.assert_allclose(pdf.presence, result.presence)
        assert pdf.step.tolist() == list(range(1, 97)) * 2
        for target in ("presence", "energy"):
            assert (pdf[f"{target}_q0.1"] <= pdf[f"{target}_q0.9"]).all()


def test_reg_features_only_use_information_known_at_issue():
    sessions = _sessions()
    model = ForecasterReg(sessions, timezone="Europe/Brussels")
    origin = sessions.start_time.iloc[-3] + pd.Timedelta("1h")
    complete, _, _ = model.format(sessions, inference=True, as_of=origin)
    available = sessions[sessions.start_time <= origin].copy()
    active = available.end_time_connection > origin
    available.loc[active, "end_time_connection"] = pd.NaT
    available.loc[active, "energy (kWh)"] = np.nan
    censored, _, _ = model.format(available, inference=True, as_of=origin)
    pd.testing.assert_frame_equal(complete, censored)
    assert censored.presence_now.iloc[0] == 1
    assert censored.presence_lag_1.iloc[0] == 1
    assert censored.energy_completed.iloc[0] == 0
    training, _, _ = model.format(sessions, inference=True)
    pd.testing.assert_frame_equal(training.loc[[origin]], censored, check_freq=False)
    idle, _, _ = model.format(sessions.iloc[:0], inference=True, as_of=origin)
    assert len(idle) == 1 and idle.index[0] == origin and idle.presence_now.iloc[0] == 0


def test_training_pairs_are_reproducible_and_span_the_horizon():
    model = ForecasterReg(_sessions(), horizon=96)
    model.MAX_TRAIN_PAIRS = 4096
    origins, leads = model._pairs(1024)
    np.testing.assert_array_equal(np.bincount(origins), np.full(1024, 4))
    np.testing.assert_array_equal(np.unique(leads), np.arange(1, 97))
    np.testing.assert_array_equal(leads, model._pairs(1024)[1])


def test_local_profiles_skip_weekends_and_unavailable_future_observations():
    idx = pd.date_range("2026-09-01", "2026-11-10", freq="15min", tz="Europe/Brussels")
    history = pd.Series(np.arange(len(idx), dtype=float), index=idx)
    issue = pd.Timestamp("2026-11-02 07:45", tz=idx.tz)  # Monday
    times = pd.DatetimeIndex([issue + pd.Timedelta("15min"), issue + pd.Timedelta("24h15min")])
    origins = pd.DatetimeIndex([issue, issue])
    actual = ForecasterReg._calendar_features(origins, times, history)
    censored = ForecasterReg._calendar_features(origins, times, history.loc[:issue])
    for key in actual:
        np.testing.assert_equal(actual[key], censored[key])
    assert actual["presence_day_ago"][0] == history.loc["2026-11-01 08:00"]
    assert np.isnan(actual["presence_day_ago"][1])
    assert actual["presence_week_ago"][0] == history.loc["2026-10-26 08:00"]
    for n in (5, 20):
        ref = history.loc[pd.bdate_range(end="2026-10-30", periods=n, tz=idx.tz) + pd.Timedelta("8h")]
        np.testing.assert_equal(actual[f"weekday_mean_{n}"], [ref.mean()] * 2)
        np.testing.assert_equal(actual[f"weekday_median_{n}"], [ref.median()] * 2)


def test_profile_features_during_spring_clock_change():
    idx = pd.date_range("2026-03-01", "2026-04-01", freq="15min", tz="Europe/Brussels")
    history = pd.Series(np.arange(len(idx)), index=idx)
    issues = pd.DatetimeIndex(["2026-03-28 07:00", "2026-03-29 12:00"], tz=idx.tz)
    targets = pd.DatetimeIndex(["2026-03-29 08:00", "2026-03-30 02:30"], tz=idx.tz)
    result = ForecasterReg._calendar_features(issues, targets, history)
    assert np.isnan(result["presence_day_ago"]).all()
    assert result["presence_week_ago"][0] == history.loc["2026-03-22 08:00"]
    assert result["target_dst"].tolist() == [1, 1]


def test_short_history_skips_job_without_overwriting_artifact(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline, "forecast_artifacts_dir", lambda: tmp_path)
    monkeypatch.setattr(pipeline, "charging_sessions_to_forecast_df", lambda *a, **kw: _sessions().iloc[:2])
    job = ForecastJob("test", uuid4(), True, 15, "model.pkl", "reg_prob", freq="15min")
    result = pipeline.run_forecast_job(MagicMock(), job)
    assert result["status"] == "skipped"
    assert result["reason"] == "insufficient_history_for_training"
    assert not (tmp_path / "model.pkl").exists()


def test_capacity_counts_registered_places_including_idle_chargers():
    db = MagicMock()
    pilot = uuid4()
    chargers = db.query.return_value.filter.return_value
    chargers.all.return_value = [("1",), (" 2 ",), ("Type2",), ("0",)]
    assert pipeline._pilot_capacity(db, pilot) == 4
    db.query.assert_called_once_with(pipeline.Chargers.plugs)
    condition = db.query.return_value.filter.call_args.args[0]
    assert condition.compare(pipeline.Chargers.id_pilot == pilot)
    chargers.all.return_value = []
    assert pipeline._pilot_capacity(db, pilot) == 0


def test_forecast_bounds_preserve_quantiles_and_separate_energy_units():
    raw = pd.DataFrame({
        "presence": [1.2, -0.8, 12.5],
        "presence_q0.01": [-2.0, -1.0, 0.2],
        "presence_q0.5": [0.3, -0.1, 8.25],
        "presence_q0.99": [14.03, 4.5, 10.9],
        "energy_consumed": [21.0, -3.0, 0.1],
        "energy_q0.9": [24.0, -1.0, 21.5],
        "step": [1, 2, 3],
    })
    pred = pipeline._apply_reg_post_processing(raw, capacity=10)
    np.testing.assert_array_equal(pred.presence, [1.2, 0, 10])
    values = pred.filter(like="presence_q").to_numpy()
    np.testing.assert_array_equal(values, [[0, 0.3, 10], [0, 0, 4.5], [0.2, 8.25, 10]])
    assert (np.diff(values, axis=1) >= 0).all()
    assert pred.energy_consumed.tolist() == [21.0, 0.0, 0.1]
    assert pred["energy_q0.9"].tolist() == [24.0, 0.0, 21.5]
    assert pred.step.equals(raw.step)
    assert raw["presence_q0.99"].iloc[0] == 14.03
    assert pipeline._quantile_dict_from_row(pred.iloc[0]) == {
        "presence_q0.01": 0.0, "presence_q0.5": 0.3, "presence_q0.99": 10.0, "energy_q0.9": 24.0,
    }
    empty = pipeline._apply_reg_post_processing(raw, capacity=0)
    assert (empty.filter(like="presence") == 0).all().all()
    with pytest.raises(ValueError, match="capacity"):
        pipeline._apply_reg_post_processing(raw, -1)


@pytest.mark.parametrize("kind", ["reg", "reg_prob"])
def test_artifact_retraining_and_job_during_idle_period(tmp_path, monkeypatch, kind):
    monkeypatch.setattr(pipeline, "forecast_artifacts_dir", lambda: tmp_path)
    job = ForecastJob("test", uuid4(), True, 15, "model.pkl", kind, freq="15min", horizon=4)
    path = tmp_path / job.artifact_path
    if kind == "reg_prob":
        old = ForecasterRegProb(_sessions(), horizon=4)
        old.artifact_key = (3, *pipeline._artifact_key(job)[1:])
    else:
        old = {"old": "per-step models"}
    path.write_bytes(pickle.dumps(old))
    monkeypatch.setattr(
        pipeline, "charging_sessions_to_forecast_df",
        lambda *args, **kw: _sessions().iloc[:0] if kw.get("include_open") else _sessions(),
    )
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = [("1",)]
    for first in (True, False):
        result = pipeline.run_forecast_job(db, job)
        assert result == {"artifact_trained": first, "status": "ok", "rows": 4}
        rows = db.add_all.call_args.args[0]
        assert all(0 <= row.presence <= 1 for row in rows)
        if kind == "reg_prob":
            for row in rows:
                qs = row.quantiles_json
                assert all(0 <= qs[f"presence_q{q}"] <= 1 for q in ForecasterRegProb.DEFAULT_QUANTILES)
                assert all(qs[f"energy_q{q}"] >= 0 for q in ForecasterRegProb.DEFAULT_QUANTILES)
        assert rows[0].origin_time.minute % 15 == 0
        assert rows[0].origin_time.second == 0
        assert rows[0].forecast_time == rows[0].origin_time + pd.Timedelta("15min")
        assert rows[-1].forecast_time == rows[0].origin_time + pd.Timedelta("1h")
