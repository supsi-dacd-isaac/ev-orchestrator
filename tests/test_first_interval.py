"""Anonymous 23:55, midnight and 00:05 examples from the forecast guide."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pandas as pd
import pytest

from test_forecast_input_modes import isolated_db as isolated_db
from test_live_persistence import seed
from app.models import Actions, ChargingSessions, EvPilotForecastTimeseries
from app.services.ev_forecast import celery_pipeline as pipeline
from app.services.ev_forecast import ev_total_forecaster as models
from app.services.ev_forecast import first_interval, timestral_adapter
from app.services.ev_forecast.forecast_manifest import ManualIssue, job_from_row


def minute(n):
    return datetime(2027, 1, 8, tzinfo=timezone.utc) + timedelta(minutes=n)


def add_reading(db, session, stamp, cumulative, power=6, full=False):
    db.add(Actions(id=uuid4(), id_cs=session.id, current_time=minute(stamp),
                   current_power_kw=power, energy_delivered_kwh=cumulative,
                   is_fully_charged=full, cumulative_duration_probability=0,
                   probability_disconnection=0))


def example(db):
    _, pilot, job = seed(db, minute(0))
    station = db.query(ChargingSessions).first().id_charger
    db.query(Actions).delete()
    db.query(ChargingSessions).filter(ChargingSessions.start_time >= minute(-65)).delete()
    job.enabled, job.timezone = True, "UTC"
    job.options = {"history_weeks": 2, "use_connection_ages": True}
    cars = []
    for stamp in (-15, -10, 3):
        # A later departure and total may already be stored in a replay database.
        car = ChargingSessions(id=uuid4(), id_charger=station, start_time=minute(stamp),
                               end_time=minute(12), energy_delivered_kwh=77,
                               forecasted_energy_kwh=0, forecasted_energy_kwh_std=0,
                               forecasted_duration_hours=0, forecasted_duration_hours_std=0)
        db.add(car)
        cars.append(car)
    db.flush()
    a, b, c = cars
    add_reading(db, a, -5, 1)
    add_reading(db, a, 0, 1.5)
    add_reading(db, a, 5, 2)
    add_reading(db, a, 6, 25)
    add_reading(db, b, -5, .3, 0, full=True)
    add_reading(db, c, 5, .1, 3)
    db.commit()
    return pilot, job, cars


@pytest.mark.parametrize("kind", ["sim", "reg", "reg_prob", "timestral"])
def test_first_point_and_quantiles(kind, monkeypatch, isolated_db):
    factory, _ = isolated_db
    grid = pd.date_range(minute(15), periods=96, freq="15min")
    with factory() as db:
        _, row, _ = example(db)
        row.kind = kind
        db.commit()

        # Fix raw model values to test both model inputs and the exact blend.
        def sim(**kwargs):
            assert kwargs["start_time"] == minute(0)
            assert sum(kwargs["observed_counts"].values()) == expected_count
            return pd.DataFrame({"connected_evs": 3., "energy_delivered_kwh": 3.}, index=grid)

        def regression(features, history=None):
            assert features.presence_now.iloc[-1] == expected_count
            assert history.index[-1] == minute(0)
            assert history.iloc[-1] == pytest.approx(25 / 15)
            return pd.DataFrame({"time": grid, "presence": 3., "energy_consumed": 3.,
                                 "presence_q0.1": 1.5, "presence_q0.9": 7.,
                                 "energy_q0.1": 0., "energy_q0.9": 6.})

        def foundation(history, future, **kwargs):
            assert history.index[-1] == minute(0)
            assert history.iloc[-1] == pytest.approx(25 / 15)
            return pd.DataFrame({"time": future, "presence": 3., "presence_q0.1": 1.5})

        if kind == "timestral":
            monkeypatch.setattr(timestral_adapter, "get_timestral_weights_dir", lambda size: None)
            monkeypatch.setattr(timestral_adapter, "forecast_timestral", foundation)
        else:
            if kind == "sim":
                model = object.__new__(models.ForecasterSim)
                model.predict = sim
            else:
                cls = models.ForecasterReg if kind == "reg" else models.ForecasterRegProb
                model = cls(pd.DataFrame(), use_connection_ages=True)
                model.predict = model.predict_pdf = regression
            monkeypatch.setattr(pipeline, "_ensure_model", lambda *a, **kw: (model, {}))

        for offset, explicit in [(-5, True), (0, True), (5, True), (5, False)]:
            expected_count = 3 if offset == 5 else 2
            manual = ManualIssue(uuid4(), minute(15) if explicit else None)
            job = replace(job_from_row(row), manual=manual)
            result = pipeline.run_forecast_job(db, job, issue_time=minute(offset))
            assert result["rows"] == 96
            first = manual.points[0]
            assert first.origin_time == minute(0) and first.run_at == minute(offset)
            assert [p.forecast_time for p in manual.points] == list(grid)
            assert all(p.presence == 3 for p in manual.points[1:])
            assert all(p.energy_kwh == (None if kind == "timestral" else 3) for p in manual.points[1:])
            if offset < 0:
                assert first.forecast_context["persistence"]["known_energy_kwh"] == .5
            if offset <= 0:
                assert "first_interval" not in first.forecast_context
                assert first.presence == 3
                continue
            info = first.forecast_context["first_interval"]
            assert info["vehicle_minutes"] == 12 and info["observed_minutes"] == 5
            assert first.presence == pytest.approx((12 + 3 * 10) / 15)
            if kind != "timestral":
                assert info["measured_energy_kwh"] == pytest.approx(.6)
                assert first.energy_kwh == pytest.approx(2.6)
            else:
                assert "measured_energy_kwh" not in info and first.energy_kwh is None
            if kind in ("timestral", "reg_prob"):
                assert first.quantiles_json["presence_q0.1"] == pytest.approx(1.8)
                assert manual.points[1].quantiles_json["presence_q0.1"] == 1.5
            if kind == "reg_prob":
                assert first.quantiles_json["presence_q0.9"] == pytest.approx((12 + 5 * 10) / 15)
                assert first.quantiles_json["energy_q0.1"] == pytest.approx(.6)
                assert first.quantiles_json["energy_q0.9"] == pytest.approx(4.6)

        # A queued scheduled run starts after the grid boundary. Count only
        # measurements confirmed by the watermark, even when later events exist.
        row.options = {**row.options, "max_live_age_minutes": 5, "live_valid_at": minute(5).isoformat()}
        db.commit()
        pipeline.run_forecast_job(db, job_from_row(row), issue_time=minute(7), scheduled_start=minute(0))
        published = db.query(EvPilotForecastTimeseries).order_by(EvPilotForecastTimeseries.forecast_time).all()
        assert len(published) == 96
        assert published[0].forecast_context["first_interval"]["observed_minutes"] == 5
        assert published[0].presence == pytest.approx(2.8)
        assert published[1].presence == 3


def test_energy_coverage_and_disconnects(isolated_db):
    factory, _ = isolated_db
    with factory() as db:
        pilot, _, (a, b, c) = example(db)

        def observe():
            db.flush()
            return first_interval.observe(db, pilot, minute(0), minute(5), energy=True)

        # Last common meter time is 00:02, before the third vehicle arrived.
        add_reading(db, a, 2, 1.7)
        db.query(Actions).filter_by(id_cs=c.id).delete()
        info = observe()
        assert info["vehicle_minutes"] == 12
        assert info["energy_observed_minutes"] == 2
        assert info["measured_energy_kwh"] == pytest.approx(.2)
        point = EvPilotForecastTimeseries(origin_time=minute(0), forecast_time=minute(15),
                                         forecast_context={"first_interval": info},
                                         presence=3, energy_kwh=3)
        first_interval.combine(point, 5)
        assert point.energy_kwh == pytest.approx(.2 + 3 * 13 / 15)

        # A session that ended during the interval contributes both quantities.
        c.end_time, c.energy_delivered_kwh = minute(4), .05
        info = observe()
        assert info["vehicle_minutes"] == 11
        assert info["measured_energy_kwh"] == pytest.approx(.55)

        # A missing baseline cannot be reconstructed from later totals or kW.
        db.query(Actions).filter_by(id_cs=a.id, current_time=minute(0)).delete()
        info = observe()
        assert info["measured_energy_kwh"] is None and info["energy_observed_minutes"] == 0
        point.forecast_context, point.energy_kwh = {"first_interval": info}, 3
        first_interval.combine(point, 1)
        assert point.energy_kwh == 3 and point.presence == 1

        # No live session is a known zero under a complete feed.
        for car in (a, b, c):
            car.end_time = minute(0)
            car.start_time = minute(-15)
        info = observe()
        assert info["measured_energy_kwh"] == info["vehicle_minutes"] == 0
        assert info["energy_observed_minutes"] == 5
