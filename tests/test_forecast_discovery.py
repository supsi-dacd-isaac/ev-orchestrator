"""A confirmed discovery must agree with the reviewed, pilot-scoped plan."""

from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.api.routes import forecast_management as routes
from app.models import Chargers, ChargingSessions, ForecastJobDB, Owners, Pilot
from app.services.common.auth import TokenData, get_current_user
from test_forecast_input_modes import isolated_db as isolated_db


def test_discover_review_confirm(isolated_db, monkeypatch):
    session, _ = isolated_db
    monkeypatch.setattr(routes, "SessionLocal", session)
    admin, pilot, other = uuid4(), uuid4(), uuid4()
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_current_user] = lambda: TokenData(
        admin, "demo", "admin"
    )
    client = TestClient(app)
    root = f"/forecaster/pilot/{pilot}/management"
    url = root + "/history"
    with session() as db:
        db.add(Owners(id=admin, user="demo", company_name="test", password="unused"))
        db.flush()
        for pid in (pilot, other):
            db.add(
                Pilot(
                    id=pid, id_owner=admin, name=str(pid), timezone_name="Europe/Zurich"
                )
            )
            db.flush()
            db.add(
                ForecastJobDB(
                    id=uuid4(),
                    id_pilot=pid,
                    job_id=str(pid),
                    kind="sim",
                    artifact_path="base.pkl",
                    enabled=False,
                )
            )
        db.add_all(
            [
                Chargers(
                    id=uuid4(),
                    id_pilot=pid,
                    name=name,
                    type="AC",
                    plugs=plugs,
                    nominal_power=22,
                    latitude=1,
                    longitude=2,
                )
                for pid, name, plugs in ((pilot, "Existing", "2"), (other, "New", "3"))
            ]
        )
        db.commit()

    content = """id_charger;start_time;end_time;energy_delivered_kwh
New;2025-01-01T23:15:00Z;2025-01-02T02:00:00Z;4
New;2025-01-02T00:00:00Z;2025-01-02T03:00:00Z;5
New;2025-01-02T02:00:00Z;2025-01-02T04:00:00Z;0
Alias;2025-01-04T00:00:00Z;2025-01-04T01:00:00Z;2
Alias;2025-01-04T00:00:00Z;2025-01-04T01:00:00Z;2
"""
    assert client.post(url, json={"csv": content}).json()["rejected"] == 5

    def preview(opts, text=content, confirm=None):
        r = client.post(
            url, json={"discovery": opts, "csv": text, "confirmation": confirm}
        )
        assert r.status_code == 200, r.text
        return r.json()

    initial = preview({})
    p = initial["plan"]
    assert p["peak"] == 2 and p["capacity"] == 5
    assert (
        p["days_with_arrivals"] == 2 and p["span_days"] == 3 and p["zero_energy"] == 1
    )
    assert initial["duplicates"] == 1 and initial["accepted"] == 4
    assert p["stations"][1]["plugs"] == 2 and p["stations"][1]["existing_id"] is None
    opts = {
        "edits": [
            {"source": "Alias", "name": "Existing"},
            {"source": "New", "name": "Corrected", "plugs": 3, "nominal_power": 7.4},
        ],
        "latitude": 46,
        "longitude": 8.9,
    }
    bad = content + "X;bad;bad;-2\n"
    invalid = preview(opts, bad)
    assert invalid["rejected"] == 1
    assert not preview(opts, bad, invalid["digest"])["imported"]
    assert (
        client.post(
            url,
            json={"discovery": opts, "csv": content, "confirmation": initial["digest"]},
        ).status_code
        == 422
    )
    current = preview(opts)
    assert (
        current["plan"]["capacity"] == 5
        and current["plan"]["stations"][0]["existing_id"]
    )
    assert (
        client.post(
            url.replace(str(pilot), str(other)),
            json={"discovery": opts, "csv": content, "confirmation": current["digest"]},
        ).status_code
        == 422
    )
    assert client.get(url).json()["sessions"] == 0
    assert client.get(root).json()["capacity"] == 2
    done = preview(opts, confirm=current["digest"])
    assert (done["imported"], done["created"]) == (4, 1)
    assert client.get(root).json()["capacity"] == 5
    assert (
        client.post(
            url,
            json={"csv": content, "discovery": opts, "confirmation": current["digest"]},
        ).status_code
        == 422
    )
    again = preview(opts)
    assert again["duplicates"] == 5 and not again["accepted"]
    assert not preview(opts, confirm=again["digest"])["created"]
    assert preview(opts, content.replace(";4\n", ";11\n"))["rejected"] == 1
    with session() as db:
        assert db.query(ChargingSessions).count() == 4
        stations = {
            s.name: s for s in db.scalars(select(Chargers).filter_by(id_pilot=pilot))
        }
        assert set(stations) == {"Existing", "Corrected"}
        assert stations["Existing"].nominal_power == 22
        new = stations["Corrected"]
        assert new.nominal_power == 7.4 and new.latitude == 46 and new.id_owner == admin
        assert new.control_policy is None and new.control_algorithm is None
        assert not db.query(ForecastJobDB).filter_by(id_pilot=pilot).one().enabled
    app.dependency_overrides[get_current_user] = lambda: TokenData(
        admin, "demo", "guest"
    )
    assert client.post(url, json={"csv": content, "discovery": {}}).status_code == 403
