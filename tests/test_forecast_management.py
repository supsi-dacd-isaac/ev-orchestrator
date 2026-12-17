from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_forecast_input_modes import isolated_db as isolated_db

from app.api.routes import forecast_management as routes
from app.api.routes import forecaster, on_demand
from app.celery_apps.worker import celery_app
from app.models import (
    Chargers,
    ChargingSessions,
    EvPilotForecastTimeseries,
    ForecastJobDB,
    ForecastOperation,
    Owners,
    Pilot,
)
from app.services.common.auth import TokenData, get_current_user
from app.services.ev_forecast import celery_pipeline as pipeline
from app.services.ev_forecast import management as mg


def test_operator_lifecycle(isolated_db, monkeypatch, tmp_path):
    factory, engine = isolated_db
    for m in (routes, forecaster, on_demand):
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
    history = client.get(root + "/history").json()
    assert history["sessions"] == 230
    assert history["presence"][-1]["estimated_energy_kWh"] == 1.0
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
    for invalid in (
        {"start": test["end"]},
        {"end": (mg.now() + timedelta(days=1)).isoformat()},
        {"start": (cutoff - timedelta(minutes=1)).isoformat()},
        {"end": (cutoff + timedelta(hours=12)).isoformat()},
        {"stride_minutes": 16},
    ):
        assert (
            client.post(root + "/backtest", json={**test, **invalid}).status_code == 422
        )
    # The first origin is before the cutoff, the second exactly at it.
    earlier = cutoff - timedelta(days=1)
    mixed = {
        **test,
        "start": earlier.astimezone(timezone(timedelta(hours=1))).isoformat(),
        "end": (cutoff + timedelta(days=1)).isoformat(),
    }
    pending_overlap = post("/backtest", mixed)
    assert pending_overlap["config"]["issues_before_cutoff"] == 1
    assert "training cutoff" in pending_overlap["config"]["warning"]
    overlap = finish(pending_overlap)
    assert overlap["config"] == pending_overlap["config"]
    assert overlap["summary"]["origins"] == [earlier.isoformat(), cutoff.isoformat()]
    assert overlap["summary"]["metrics"]["all"]["n"] == 192
    with factory() as db:
        pinned = mg.version_job(db.get(ForecastOperation, UUID(v["id"])))
        # Operational inference must still reject a fit from the future.
        assert pipeline._ensure_model(db, pinned, as_of=earlier)[0] is None
    versions = root + "/versions/"
    pending_test = post("/backtest", test)
    assert pending_test["config"]["issues_before_cutoff"] == 0
    assert pending_test["config"]["warning"] is None
    assert client.delete(versions + v["id"]).status_code == 409
    bt = finish(pending_test)
    assert client.delete(versions + bt["id"]).status_code == 404
    assert bt["summary"]["metrics"]["all"]["n"] == 288
    points = client.get(root + "/operations/" + bt["id"] + "/series/2").json()
    assert len(points) == 96
    assert all(p["energy_kWh"] >= 0 and p["energy_quantiles"] is None for p in points)
    assert sum(p["estimated_energy_kWh"] for p in points) == 64
    assert not client.get(root).json()["issues"]

    def switch(version, previous):
        return post("/activate", {"version_id": version, "expected_active": previous})

    assert not switch(v["id"], None)["enabled"]
    assert client.delete(versions + v["id"]).status_code == 409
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
    curve_id = curve["id"]
    assert curve["summary"]["metrics"]["all"]["pinball"] >= 0
    diagnostic = finish(
        post("/backtest", {**mixed, "version_id": reg["id"], "end": cutoff.isoformat()})
    )
    assert diagnostic["config"]["warning"]
    assert diagnostic["config"]["issues_before_cutoff"] == 1
    assert diagnostic["summary"]["metrics"]["all"]["n"] == 96
    assert diagnostic["summary"]["metrics"]["all"]["pinball"] >= 0
    assert diagnostic["summary"]["origins"] == [earlier.isoformat()]
    points = client.get(root + "/operations/" + diagnostic["id"] + "/series/0").json()
    assert all(len(p["energy_quantiles"]) == 11 for p in points)
    assert all(p["energy_quantiles"]["0.9"] >= p["energy_quantiles"]["0.1"] >= 0 for p in points)
    assert switch(reg["id"], v["id"])["enabled"]
    with factory() as db:
        assert db.query(EvPilotForecastTimeseries).count() == 0
        j = mg.version_job(db.get(ForecastOperation, UUID(reg["id"])))
        result = pipeline.run_forecast_job(db, j)
        assert result["rows"] == 96 and not result["artifact_trained"]
        assert db.query(ChargingSessions).count() == 230
    stamp = client.get(root).json()["issues"][0]
    published = post("/published", {"run_at": stamp})
    assert len(published) == 96
    assert all(p["energy_kWh"] >= 0 and len(p["energy_quantiles"]) == 11 for p in published)
    assert all(p["estimated_energy_kWh"] is None for p in published)
    assert switch(v["id"], reg["id"])["model"] == "sim"
    with factory() as db:
        with pytest.raises(pipeline.ForecastSuperseded):
            pipeline.run_forecast_job(db, replace(j, guard_active=True))
        db.rollback()
        assert db.query(EvPilotForecastTimeseries).count() == 96
        lost = mg.enqueue(db, pilot, "train", v["config"])
        assert queued.pop() == (mg.QUEUE, lost.id)
        lost.updated_at = mg.now() - timedelta(hours=2)
        db.commit()
        mg.schedule_training(db)
        db.refresh(lost)
        assert lost.status == "failed"
        mg.execute(db, lost.id)
        assert lost.status == "failed"
    # Atomic switch + timer, with optimistic locking independent of inference.
    previous = client.get(root).json()
    schedule = {"enabled": False, "predict_periodicity_minutes": 15}
    body = {
        "version_id": reg["id"],
        "expected_active": v["id"],
        "expected_schedule": {k: previous[k] for k in schedule},
        "schedule": schedule,
    }
    assert (
        client.post(
            root + "/activate",
            json={**body, "schedule": {**schedule, "predict_periodicity_minutes": 0}},
        ).status_code
        == 422
    )
    assert (
        client.post(
            root + "/activate", json={**body, "expected_schedule": schedule}
        ).status_code
        == 409
    )
    assert client.get(root).json()["active_version_id"] == v["id"]
    changed = post("/activate", body)
    assert not changed["enabled"] and changed["predict_periodicity_minutes"] == 15
    assert client.get(root).json()["next_estimate"] is None
    # Train on a separate clock, even with automatic publication turned off.
    timer = {
        "version_id": reg["id"],
        "expected_active": reg["id"],
        "expected_schedule": {**schedule, "retrain_days": None},
        "schedule": {**schedule, "retrain_days": 7},
    }
    for invalid in (0, 366, 1.5, True):
        bad = {**timer, "schedule": {**schedule, "retrain_days": invalid}}
        assert client.post(root + "/activate", json=bad).status_code == 422
    next_at = post("/activate", timer)["next_retrain_at"]
    assert datetime.fromisoformat(next_at) > mg.now() + timedelta(days=6)
    assert client.post(root + "/activate", json=timer).status_code == 409
    # Older callers changing only the issuance interval must preserve the timer.
    assert post("/activate", {**timer, "expected_schedule": schedule, "schedule": schedule})["next_retrain_at"] == next_at
    with factory() as db:
        mg.schedule_training(db)
        assert not queued
        row = db.query(ForecastJobDB).filter_by(id_pilot=pilot).one()
        row.next_retrain_at = mg.now() - timedelta(days=15)
        db.commit()
        mg.schedule_training(db)
        mg.schedule_training(db)
        assert len(queued) == 1
        assert mg.now() + timedelta(days=5) < row.next_retrain_at <= mg.now() + timedelta(days=6)
    refreshed = finish({"id": str(queued[0][1])})
    assert refreshed["config"]["scheduled_from"] == reg["id"]
    assert refreshed["config"]["job"]["options"]["snapshot_id"] != snapshot
    assert refreshed["summary"]["sessions"] == 230
    state = client.get(root).json()
    assert state["options"]["snapshot_id"] == snapshot
    assert state["active_version_id"] == reg["id"] and not state["enabled"]
    assert state["retrain_days"] == 7
    stop = {**timer, "expected_schedule": timer["schedule"], "schedule": timer["expected_schedule"]}
    assert post("/activate", stop)["next_retrain_at"] is None
    assert "retrain_days" not in client.get(root).json()["options"]
    endpoint = url + "/forecast"
    assert client.post(endpoint, json={"expected_active": v["id"]}).status_code == 409
    assert client.post(endpoint, json={"kind": "sim"}).status_code == 422

    def check_request():
        r = client.post(endpoint, json={"wait_seconds": 0})
        assert r.status_code == 202, r.text
        assert r.headers["Retry-After"] == "2"
        return r.json()["request_id"]

    before = client.get(root).json()
    request_id = check_request()
    assert check_request() == request_id
    assert queued.pop() == ("celery", UUID(request_id)) and not queued
    path = endpoint + "/" + request_id
    assert client.get(path).status_code == 202
    assert client.get(path.replace(str(pilot), str(other))).status_code == 404
    assert client.get(endpoint + "/" + v["id"]).status_code == 404
    with factory() as db:
        on_demand.service.process(db, UUID(request_id))
        on_demand.service.process(db, UUID(request_id))
    curve = client.get(path)
    assert curve.status_code == 200, curve.text
    actual = curve.json()
    assert actual["forecast_context"]["version_id"] == reg["id"]
    assert actual["forecast_context"]["trigger"] == "on_demand"
    assert len(actual["points"]) == 96 and len(actual["points"][0]["quantiles"]) == 11
    assert len(actual["points"][0]["energy_quantiles"]) == 11
    assert (
        client.get(url + "/total_occupancy").json()[0]["forecast_context"]["request_id"]
        == request_id
    )
    after = client.get(root).json()
    assert len(after["issues"]) == len(before["issues"]) + 1
    assert not after["enabled"] and after["last_result"] == before["last_result"]
    assert after["operations"] == before["operations"]
    future = (mg.now() + timedelta(days=3)).replace(
        hour=14, minute=0, second=0, microsecond=0
    )
    assert (
        client.post(
            endpoint, json={"forecast_at": future.replace(tzinfo=None).isoformat()}
        ).status_code
        == 422
    )
    assert (
        client.post(
            endpoint, json={"forecast_at": future.replace(minute=1).isoformat()}
        ).status_code
        == 422
    )
    assert client.post(endpoint, json={"wait_seconds": 31}).status_code == 422
    wanted = {"forecast_at": future.isoformat(), "wait_seconds": 0}
    requested = client.post(endpoint, json=wanted).json()
    with factory() as db:
        on_demand.service.process(db, queued.pop()[1])
    custom = client.get(endpoint + "/" + requested["request_id"]).json()
    assert datetime.fromisoformat(custom["points"][0]["timestamp"]) == future
    assert datetime.fromisoformat(
        custom["points"][-1]["timestamp"]
    ) == future + timedelta(minutes=15 * 95)
    assert len(custom["points"]) == 96 and len(custom["points"][0]["quantiles"]) == 11
    assert client.get(root).json()["issues"] == after["issues"]
    pending_id = check_request()
    queued.pop()
    assert not switch(v["id"], reg["id"])["enabled"]
    with factory() as db:
        on_demand.service.process(db, UUID(pending_id))
    assert client.get(endpoint + "/" + pending_id).json()["detail"] == "job_changed"
    assert client.get(path).json() == actual

    def execute_now(name, args, queue, **kw):
        assert name == "ev_forecast.on_demand" and queue == "celery"
        with factory() as db:
            on_demand.service.process(db, UUID(args[0]))

    monkeypatch.setattr(celery_app, "send_task", execute_now)
    app.dependency_overrides[get_current_user] = lambda: TokenData(
        owner, "test", "user"
    )
    assert (
        client.post(endpoint, json=wanted).json()["detail"]
        == "future_live_data_unavailable"
    )
    generated = client.post(endpoint)
    assert generated.status_code == 200, generated.text
    assert generated.json()["forecast_context"]["model"] == "sim"
    assert client.get(path).json() == actual
    app.dependency_overrides[get_current_user] = lambda: TokenData(
        other, "test", "user"
    )
    assert client.post(endpoint).status_code == client.get(path).status_code == 403
    app.dependency_overrides[get_current_user] = lambda: TokenData(
        owner, "test", "admin"
    )
    with monkeypatch.context() as mock_queue:
        mock_queue.setattr(
            celery_app,
            "send_task",
            lambda name, args, queue, **kw: queued.append((queue, UUID(args[0]))),
        )
        fallback = finish(
            post(
                "/train",
                {
                    "job": {
                        "kind": "sim",
                        "options": {
                            "input_mode": "live",
                            "snapshot_id": snapshot,
                            "max_live_age_minutes": 15,
                            "on_stale": "calendar_only",
                            "fallback_kind": "sim",
                        },
                    },
                },
            )
        )
    on = post(
        "/activate",
        {
            "version_id": fallback["id"],
            "expected_active": v["id"],
            "schedule": {"enabled": True, "predict_periodicity_minutes": 5},
        },
    )
    assert on["enabled"] and on["predict_periodicity_minutes"] == 5
    estimate = datetime.fromisoformat(client.get(root).json()["next_estimate"])
    assert estimate.minute % 5 == estimate.second == estimate.microsecond == 0
    assert client.delete(versions + fallback["id"]).status_code == 409
    fallback_result = client.post(endpoint, json=wanted)
    assert fallback_result.status_code == 200, fallback_result.text
    assert (
        fallback_result.json()["forecast_context"]["reason"]
        == "future_live_data_unavailable"
    )
    assert fallback_result.json()["forecast_context"]["input_mode"] == "calendar_only"
    assert (
        datetime.fromisoformat(fallback_result.json()["points"][0]["timestamp"])
        == future
    )
    assert switch(None, fallback["id"])["model"] == "sim"
    assert client.get(root).json()["enabled"]

    # Remove both artifacts of a former live version without touching shared data.
    stored = tmp_path / "versions" / str(pilot)
    fallback_dir = stored / fallback["id"]
    assert {p.name for p in fallback_dir.iterdir()} == {
        "sim-live.pkl",
        "sim-calendar.pkl",
    }
    with monkeypatch.context() as failure:

        def unavailable(*args, **kwargs):
            raise PermissionError("read-only volume")

        failure.setattr(mg.shutil, "rmtree", unavailable)
        assert client.delete(versions + fallback["id"]).status_code == 503
        assert (
            client.get(root + "/operations/" + fallback["id"]).json()["status"]
            == "deleting"
        )
        assert (
            client.post(
                root + "/activate",
                json={"version_id": fallback["id"], "expected_active": None},
            ).status_code
            == 409
        )
    assert client.delete(versions + fallback["id"]).status_code == 200
    assert not fallback_dir.exists()
    assert client.delete(versions + fallback["id"]).status_code == 404
    assert switch(v["id"], None)["enabled"]
    before = client.get(root).json()
    assert before["version_deletion"]
    other_versions = versions.replace(str(pilot), str(other))
    with factory() as db:
        db.add(
            ForecastJobDB(
                id=uuid4(),
                id_pilot=other,
                job_id="other",
                enabled=False,
                kind="sim",
                artifact_path="other.pkl",
            )
        )
        db.commit()
    assert client.delete(other_versions + reg["id"]).status_code == 404
    assert client.delete(versions + request_id).status_code == 404
    assert client.delete(versions + reg["id"]).json() == {
        "deleted_version_id": reg["id"]
    }
    assert not (stored / reg["id"]).exists()
    assert (stored / v["id"] / "sim-live.pkl").is_file()
    after = client.get(root).json()
    assert after["operations"] == [
        op for op in before["operations"] if op["id"] != reg["id"]
    ]
    for key in (
        "active_version_id",
        "enabled",
        "predict_periodicity_minutes",
        "snapshots",
        "issues",
    ):
        assert before[key] == after[key]
    assert client.get(root + "/operations/" + reg["id"]).status_code == 404
    saved = client.get(root + "/operations/" + diagnostic["id"]).json()
    assert saved["config"]["warning"] == diagnostic["config"]["warning"]
    assert client.get(path).json() == actual
    assert len(post("/published", {"run_at": stamp})) == 96
    assert len(client.get(root + "/operations/" + curve_id + "/series/0").json()) == 96
    assert (
        client.post(
            root + "/backtest", json={**test, "version_id": reg["id"]}
        ).status_code
        == 404
    )
    assert (
        client.post(
            root + "/activate",
            json={"version_id": reg["id"], "expected_active": v["id"]},
        ).status_code
        == 404
    )
    assert switch(None, v["id"])["enabled"]
    with monkeypatch.context() as mock_queue:
        mock_queue.setattr(celery_app, "send_task", lambda *a, **k: None)
        req = check_request()
        with factory() as db:
            op = db.get(ForecastOperation, UUID(req))
            op.created_at = mg.now() - timedelta(minutes=6)
            db.commit()
        assert client.get(endpoint + "/" + req).status_code == 503
        with factory() as db:
            on_demand.service.process(db, UUID(req))
            assert db.get(ForecastOperation, UUID(req)).status == "failed"
    app.dependency_overrides[get_current_user] = lambda: TokenData(
        owner, "test", "guest"
    )
    assert client.get(root).status_code == 403
    assert client.delete(versions + v["id"]).status_code == 403
    assert client.post(endpoint).status_code == client.get(path).status_code == 403


def test_delete_only_version_storage(isolated_db, monkeypatch, tmp_path):
    factory, _ = isolated_db
    monkeypatch.setattr(routes, "SessionLocal", factory)
    monkeypatch.setattr(pipeline, "forecast_artifacts_dir", lambda: tmp_path)
    owner, pilot, local, ts, busy = [uuid4() for _ in range(5)]
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_current_user] = lambda: TokenData(
        owner, "test", "admin"
    )
    client = TestClient(app)
    root = f"/forecaster/pilot/{pilot}/management"
    versions = root + "/versions/"

    def training(uid, kind, status="ready", age=0):
        return ForecastOperation(
            id=uid,
            id_pilot=pilot,
            kind="train",
            status=status,
            created_at=mg.now() - timedelta(days=age),
            updated_at=mg.now(),
            config={"job_id": "test", "job": {"kind": kind}},
            summary={},
        )

    with factory() as db:
        db.add(Owners(id=owner, user="op", company_name="test", password="unused"))
        db.flush()
        db.add(Pilot(id=pilot, id_owner=owner, name="Pilot", timezone_name="UTC"))
        db.flush()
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
        db.add_all(
            [
                training(local, "reg", age=90),
                training(ts, "timestral", age=90),
                training(busy, "sim", status="running"),
            ]
        )
        db.add_all(training(uuid4(), "sim", "failed") for _ in range(100))
        db.commit()
    assert {str(local), str(ts)} <= {
        op["id"] for op in client.get(root).json()["operations"]
    }
    assert client.delete(versions + str(busy)).status_code == 409
    weights = tmp_path / "weights"
    weights.mkdir()
    checkpoint = weights / "shared.bin"
    checkpoint.write_bytes(b"shared")
    assert client.delete(versions + str(ts)).status_code == 200
    # A missing mount must not silently orphan a local fit. Also reject links
    # to another version or to a shared weights directory.
    assert client.delete(versions + str(local)).status_code == 503
    folder = tmp_path / "versions" / str(pilot) / str(local)
    folder.parent.mkdir(parents=True)
    folder.symlink_to(weights, target_is_directory=True)
    assert client.delete(versions + str(local)).status_code == 503
    assert checkpoint.read_bytes() == b"shared"
    folder.unlink()
    assert client.delete(versions + str(local)).status_code == 200
