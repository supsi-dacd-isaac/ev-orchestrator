from dataclasses import replace
from datetime import datetime, timezone, timedelta
from pathlib import Path
from uuid import uuid4, UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import forecast_management as routes
from app.api.routes import forecaster
from app.celery_apps.worker import celery_app
from app.models import (
    Owners,
    Pilot,
    Chargers,
    ForecastJobDB,
    ForecastOperation,
    EvPilotForecastTimeseries,
    ChargingSessions,
)
from app.services.common.auth import get_current_user, TokenData
from app.services.ev_forecast import management as mg, celery_pipeline as pipeline
from test_forecast_input_modes import isolated_db as isolated_db


def test_operator_lifecycle(isolated_db, monkeypatch, tmp_path):
    factory, engine = isolated_db
    for m in (routes, forecaster):
        monkeypatch.setattr(m, "SessionLocal", factory)
    monkeypatch.setattr(pipeline, "forecast_artifacts_dir", lambda: tmp_path)
    queued = []
    monkeypatch.setattr(
        celery_app,
        "send_task",
        lambda name, args, queue, **kw: queued.append((queue, UUID(args[0]))),
    )
    owner, pilot, other = uuid4(), uuid4(), uuid4()
    app = FastAPI()
    app.include_router(routes.router)
    app.include_router(forecaster.router)
    app.dependency_overrides[get_current_user] = lambda: TokenData(
        owner, "test", "admin"
    )
    client = TestClient(app)
    url = f"/forecaster/pilot/{pilot}"
    root = url + "/management"
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as session:
        for _ in range(2):
            session.exec_driver_sql(
                Path("app/db/migrations/add_forecast_management.sql").read_text()
            )
    with factory() as db:
        db.add(
            Owners(id=owner, user="operator", company_name="test", password="unused")
        )
        db.flush()
        db.add_all(
            [
                Pilot(
                    id=p, id_owner=owner, name=str(p), timezone_name="Europe/Brussels"
                )
                for p in (pilot, other)
            ]
        )
        db.flush()
        db.add(
            Chargers(
                id=uuid4(),
                id_pilot=pilot,
                name="EV1",
                type="AC",
                latitude=0,
                longitude=0,
                nominal_power=11,
                plugs="2",
            )
        )
        db.add(
            ForecastJobDB(
                id=uuid4(),
                id_pilot=pilot,
                job_id="test",
                enabled=False,
                kind="sim",
                artifact_path="base.pkl",
            )
        )
        db.commit()
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    text = "id_charger;start_time;end_time;energy_delivered_kwh\n"
    for i in range(230):
        t = start + timedelta(hours=3 * i)
        text += f"EV1;{t.isoformat()};{(t + timedelta(hours=2)).isoformat()};8\n"

    def post(path, payload):
        r = client.post(root + path, json=payload)
        assert r.is_success, r.text
        return r.json()

    assert client.get(root + "/history").json()["sessions"] == 0
    preview = post("/history", {"csv": text})
    assert preview["accepted"] == 230 and not preview["imported"]
    assert (
        client.post(
            root + "/history",
            json={"csv": text + "\n", "confirmation": preview["digest"]},
        ).status_code
        == 422
    )
    file = {"csv": text, "confirmation": preview["digest"]}
    assert post("/history", file)["imported"] == 230
    assert post("/history", file)["duplicates"] == 230
    assert client.get(root + "/history").json()["sessions"] == 230
    assert "2025-07-21" in post("/holidays", {"country": "BE", "year": 2025})

    def finish(run):
        with factory() as db:
            queue, uid = queued.pop(0)
            assert queue == mg.QUEUE and uid == UUID(run["id"])
            mg.execute(db, uid)
            mg.execute(db, uid)
        result = client.get(root + "/operations/" + run["id"]).json()
        assert result["status"] == "ready", result
        return result

    cutoff = start + timedelta(days=20)
    baseline = {
        "job": {
            "kind": "sim",
            "timezone": "Europe/Brussels",
            "options": {"statistics_resolution_minutes": 60},
        },
        "end": cutoff.isoformat(),
    }
    assert (
        client.post(
            root + "/train",
            json={**baseline, "job": {"artifact_path": "x", "kind": "sim"}},
        ).status_code
        == 422
    )
    v = finish(post("/train", baseline))
    assert v["summary"]["sessions"] == 160
    assert (
        client.get(
            root.replace(str(pilot), str(other)) + "/operations/" + v["id"]
        ).status_code
        == 404
    )
    test = {
        "version_id": v["id"],
        "start": cutoff.isoformat(),
        "end": (cutoff + timedelta(days=3)).isoformat(),
    }
    assert (
        client.post(
            root + "/backtest", json={**test, "start": start.isoformat()}
        ).status_code
        == 422
    )
    bt = finish(post("/backtest", test))
    assert bt["summary"]["metrics"]["all"]["n"] == 288
    assert len(client.get(root + "/operations/" + bt["id"] + "/series/2").json()) == 96
    assert not client.get(root).json()["issues"]

    def switch(version, previous):
        return post("/activate", {"version_id": version, "expected_active": previous})

    assert not switch(v["id"], None)["enabled"]
    assert (
        client.post(
            root + "/activate", json={"version_id": v["id"], "expected_active": None}
        ).status_code
        == 409
    )
    assert client.patch(url + "/forecast_job", json={"kind": "reg"}).status_code == 409
    assert (
        client.patch(url + "/forecast_job", json={"enabled": True}).status_code == 200
    )
    snapshot = client.post(url + "/snapshots", json={}).json()["snapshot_id"]
    reg = finish(
        post(
            "/train",
            {
                **baseline,
                "job": {
                    "kind": "reg_prob",
                    "options": {
                        "input_mode": "calendar_only",
                        "snapshot_id": snapshot,
                        "regression": {"n_estimators": 3},
                    },
                },
            },
        )
    )
    curve = finish(post("/backtest", {**test, "version_id": reg["id"]}))
    assert curve["summary"]["metrics"]["all"]["pinball"] >= 0
    assert switch(reg["id"], v["id"])["enabled"]
    with factory() as db:
        assert db.query(EvPilotForecastTimeseries).count() == 0
        j = mg.version_job(db.get(ForecastOperation, UUID(reg["id"])))
        result = pipeline.run_forecast_job(db, j)
        assert result["rows"] == 96 and not result["artifact_trained"]
        assert db.query(ChargingSessions).count() == 230
    stamp = client.get(root).json()["issues"][0]
    assert len(post("/published", {"run_at": stamp})) == 96
    assert switch(v["id"], reg["id"])["model"] == "sim"
    with factory() as db:
        with pytest.raises(pipeline.ForecastSuperseded):
            pipeline.run_forecast_job(db, replace(j, guard_active=True))
        db.rollback()
        assert db.query(EvPilotForecastTimeseries).count() == 96
        lost = mg.enqueue(db, pilot, "train", v["config"])
        lost.updated_at = mg.now() - timedelta(hours=2)
        db.commit()
        mg.schedule_training(db)
        db.refresh(lost)
        assert lost.status == "failed"
        mg.execute(db, lost.id)
        assert lost.status == "failed"
    assert switch(None, v["id"])["model"] == "sim"
    app.dependency_overrides[get_current_user] = lambda: TokenData(
        owner, "test", "guest"
    )
    assert client.get(root).status_code == 403
