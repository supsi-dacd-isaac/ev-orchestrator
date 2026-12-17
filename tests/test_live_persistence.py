from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_forecast_input_modes import isolated_db as isolated_db

from app.api.routes import forecast_management as routes, forecaster, on_demand
from app.celery_apps.worker import celery_app
from app.models import Actions, Chargers, ChargingSessions, ForecastJobDB, Owners, Pilot
from app.services.common.auth import TokenData, get_current_user
from app.services.ev_forecast import celery_pipeline as pipe
from app.services.ev_forecast.forecast_manifest import job_from_row
from app.services.ev_forecast.input_modes import ForecastOptions
from app.services.ev_forecast.persistence import project_connections


def seed(db, now):
    owner, pilot, station = uuid4(), uuid4(), uuid4()
    db.add(Owners(id=owner, user="test", password="unused", company_name="test"))
    db.flush()
    db.add(Pilot(id=pilot, name="Timing", id_owner=owner, timezone_name="Europe/Brussels"))
    db.flush()
    db.add(Chargers(id=station, id_pilot=pilot, name="test", type="AC",
                    latitude=0, longitude=0, nominal_power=22, plugs="5"))
    row = ForecastJobDB(id=uuid4(), job_id="test", id_pilot=pilot, kind="sim", freq="15min",
                        horizon=96, sim_dt_hours=.25, sim_steps=96, timezone="Europe/Brussels",
                        predict_periodicity_minutes=15, artifact_path="timing.pkl",
                        options={"use_connection_ages": True})
    db.add(row)
    db.flush()

    def session(start, end=None):
        return ChargingSessions(id=uuid4(), id_charger=station, start_time=start, end_time=end,
                                energy_delivered_kwh=7, forecasted_energy_kwh=0, forecasted_energy_kwh_std=0,
                                forecasted_duration_hours=0, forecasted_duration_hours_std=0)

    for day in range(1, 40):
        t = now - timedelta(days=day)
        db.add(session(t, t + timedelta(hours=2)))
    # A disconnection and a new arrival inside the projected minute are not
    # available at the observation cutoff, even if already present in a replay DB.
    active = session(now - timedelta(minutes=59), now + timedelta(seconds=5))
    db.add_all([active, session(now + timedelta(seconds=10))])
    db.flush()
    for stamp, kw in [(active.start_time, 1), (now, 22), (now + timedelta(seconds=1), 77)]:
        db.add(Actions(id=uuid4(), id_cs=active.id, current_time=stamp, current_power_kw=kw,
                       is_fully_charged=False, energy_delivered_kwh=1,
                       cumulative_duration_probability=0, probability_disconnection=0))
    db.commit()
    return owner, pilot, row


def test_live_clock_and_on_demand(isolated_db, monkeypatch, tmp_path):
    factory, _ = isolated_db
    for module in (routes, forecaster, on_demand):
        monkeypatch.setattr(module, "SessionLocal", factory)
    monkeypatch.setattr(pipe, "forecast_artifacts_dir", lambda: tmp_path)
    origin = (datetime.now(timezone.utc) + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    now = origin - timedelta(minutes=1)
    monkeypatch.setattr(on_demand.service, "now", lambda: now)
    monkeypatch.setattr(routes.mg, "now", lambda: now)
    with factory() as db:
        owner, pilot, row = seed(db, now)
        projected = project_connections(db, pilot, now, origin, ForecastOptions())
        assert list(projected.ages.values()) == [[1]]
        assert projected.summary["known_energy_kwh"] == pytest.approx(22 / 60)
        assert projected.summary["connections"] == 1
        assert projected.summary["power_sources"]["last_update"] == 1
        assert db.query(ChargingSessions).count() == 41

    app = FastAPI()
    app.include_router(routes.router)
    app.include_router(forecaster.router)
    app.dependency_overrides[get_current_user] = lambda: TokenData(owner, "test", "admin")
    client = TestClient(app)
    root = f"/forecaster/pilot/{pilot}"
    manage = root + "/management"

    def issue(name, args, **kwargs):
        from uuid import UUID
        with factory() as db:
            on_demand.service.process(db, UUID(args[0]))

    monkeypatch.setattr(celery_app, "send_task", issue)
    state = client.get(manage).json()
    assert state["step_minutes"] == 15 and state["live_persistence_minutes"] == 15
    keys = ("enabled", "predict_periodicity_minutes", "issue_lead_minutes", "live_persistence_minutes")
    before = {key: state[key] for key in keys}
    schedule = dict(before, enabled=True, issue_lead_minutes=1, live_persistence_minutes=1)
    body = dict(version_id=None, expected_active=None, schedule=schedule, expected_schedule=before)
    for key, bad in [("issue_lead_minutes", -1), ("live_persistence_minutes", 0),
                     ("issue_lead_minutes", 1.5), ("live_persistence_minutes", 1441)]:
        assert client.post(manage + "/activate", json={**body, "schedule": {**schedule, key: bad}}).status_code == 422
    res = client.post(manage + "/activate", json=body)
    assert res.status_code == 200, res.text
    assert client.post(manage + "/activate", json=body).status_code == 409
    state = client.get(manage).json()
    assert {key: state[key] for key in keys} == schedule
    target = origin + timedelta(minutes=15)
    request = {"forecast_at": target.isoformat()}
    response = client.post(root + "/forecast", json=request)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["forecast_context"]["input_mode"] == "live"
    assert result["forecast_context"]["persistence"]["known_energy_kwh"] == pytest.approx(22 / 60)
    assert datetime.fromisoformat(result["origin_time"]) == origin
    assert datetime.fromisoformat(result["points"][0]["timestamp"]) == target
    assert len(result["points"]) == 96
    assert not client.get(root + "/total_occupancy").json()
    now -= timedelta(seconds=1)
    assert client.post(root + "/forecast", json=request).status_code == 409
    now += timedelta(seconds=1)
    with factory() as db:
        row = db.query(ForecastJobDB).one()
        job = job_from_row(row)
        assert pipe.run_forecast_job(db, job, scheduled_start=origin, issue_time=now)["rows"] == 96
        assert db.query(ChargingSessions).count() == 41
        db.query(Actions).delete()
        db.commit()
        unknown = project_connections(db, pilot, now, origin, ForecastOptions())
        assert unknown.summary["known_energy_kwh"] is None and unknown.summary["connections"] == 1
    published = client.get(root + "/total_occupancy").json()
    assert len(published) == 96 and datetime.fromisoformat(published[0]["timestamp"]) == target
    assert published[0]["forecast_context"]["trigger"] == "scheduled"


def test_live_timestral_uses_projected_history(isolated_db, monkeypatch):
    from app.services.ev_forecast import timestral_adapter as adapter
    factory, _ = isolated_db
    origin = datetime(2026, 12, 17, 15, 0, tzinfo=timezone.utc)
    now = origin - timedelta(minutes=1)
    with factory() as db:
        _, _, row = seed(db, now)
        row.kind, row.options, row.enabled = "timestral", {"history_weeks": 2}, True
        db.commit()

        def model(history, future, **kwargs):
            assert history.index[-1] == origin and history.iloc[-1] == 1
            assert future[0] == origin + timedelta(minutes=15)
            return pd.DataFrame({"time": future, "presence": 1.0})

        monkeypatch.setattr(adapter, "forecast_timestral", model)
        monkeypatch.setattr(adapter, "get_timestral_weights_dir", lambda size: None)
        result = pipe.run_forecast_job(db, job_from_row(row), issue_time=now, scheduled_start=origin)
        assert result["rows"] == 96
