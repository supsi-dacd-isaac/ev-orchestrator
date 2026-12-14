"""Upgrade checks use only the temporary, socket-only PostgreSQL test cluster."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
import yaml
from sqlalchemy import inspect, text
from sqlalchemy.exc import ProgrammingError

from app.db import init_db, migrate
from app.models import Base, ForecastJobDB, Owners, Pilot
from test_forecast_input_modes import isolated_db as isolated_db


def old_database(factory, engine):
    owner, pilot, job = uuid4(), uuid4(), uuid4()
    with factory.begin() as db:
        db.add(Owners(id=owner, user="existing", password="unused", company_name="QA"))
        db.flush()
        db.add(Pilot(id=pilot, id_owner=owner, name="legacy"))
        db.flush()
        db.add(ForecastJobDB(id=job, id_pilot=pilot, job_id="existing", kind="sim",
                            artifact_path="site.pkl", enabled=True, predict_periodicity_minutes=15))
    with engine.begin() as conn:
        conn.exec_driver_sql("""
            DROP TABLE forecast_history_snapshots, forecast_operations;
            ALTER TABLE forecast_jobs DROP COLUMN options, DROP COLUMN active_version_id,
                DROP COLUMN legacy_config, DROP COLUMN last_result, DROP COLUMN next_retrain_at;
            ALTER TABLE ev_pilot_forecast_timeseries DROP COLUMN forecast_context,
                ALTER COLUMN energy_kwh SET NOT NULL;
        """)
    return job


def test_upgrade_keeps_legacy_job_and_is_repeatable(isolated_db, monkeypatch):
    factory, engine = isolated_db
    job = old_database(factory, engine)
    monkeypatch.setattr(init_db, "engine", engine)
    with engine.connect() as conn, pytest.raises(migrate.SchemaError, match="pending"):
        migrate.check(conn)
    init_db.init_db()
    with engine.connect() as conn:
        history = conn.exec_driver_sql("SELECT * FROM ev_schema_migrations ORDER BY version").all()
        assert [row.version for row in history] == [1, 2]
    init_db.init_db()
    with engine.connect() as conn:
        migrate.check(conn)
        assert history == conn.exec_driver_sql("SELECT * FROM ev_schema_migrations ORDER BY version").all()
    with factory() as db:
        assert db.query(Owners).count() == 1
        row = db.get(ForecastJobDB, job)
        assert row.kind == "sim" and row.enabled and row.predict_periodicity_minutes == 15
        assert row.active_version_id is None and row.options is None
        assert row.artifact_path == "site.pkl" and row.next_retrain_at is None


def test_concurrent_fresh_starts_create_one_admin(isolated_db, monkeypatch):
    factory, engine = isolated_db
    Base.metadata.drop_all(engine)
    monkeypatch.setattr(init_db, "engine", engine)
    monkeypatch.setattr(init_db, "ADMIN_INIT_PASSWORD", "for-this-test-only")
    barrier = Barrier(3, timeout=8)

    def start():
        barrier.wait()
        init_db.init_db()

    with ThreadPoolExecutor(max_workers=3) as pool:
        tasks = [pool.submit(start) for _ in range(3)]
        for task in tasks:
            task.result(timeout=35)
    with factory() as db:
        assert db.query(Owners).count() == 1
        assert db.scalar(text("SELECT count(*) FROM chargers")) == 1
        assert db.scalar(text("SELECT count(*) FROM ev_schema_migrations")) == 2


def test_late_failure_rolls_back_ddl_and_history(isolated_db, monkeypatch, tmp_path):
    factory, engine = isolated_db
    old_database(factory, engine)
    for version, name in migrate.REVISIONS:
        sql = (migrate.SQL_DIR / name).read_text()
        (tmp_path / name).write_text(sql + ("SELECT * FROM no_such_table;" if version == 2 else ""))
    with monkeypatch.context() as patch:
        patch.setattr(migrate, "SQL_DIR", tmp_path)
        with pytest.raises(ProgrammingError), engine.begin() as conn:
            migrate.upgrade(conn)
    schema = inspect(engine)
    assert not schema.has_table(migrate.HISTORY)
    assert not schema.has_table("forecast_history_snapshots")
    assert "options" not in {c["name"] for c in schema.get_columns("forecast_jobs")}
    with engine.begin() as conn:
        migrate.upgrade(conn)
        migrate.check(conn)


def test_untracked_rc_install_preserves_existing_deadline(isolated_db):
    factory, engine = isolated_db
    job = old_database(factory, engine)
    with engine.begin() as conn:
        for _, name in migrate.REVISIONS:
            conn.exec_driver_sql((migrate.SQL_DIR / name).read_text())
        conn.execute(text("""
            UPDATE forecast_jobs SET kind='reg', active_version_id=:version,
            options='{"retrain_days": 7}', next_retrain_at='2027-01-01 00:00:00+00'
            WHERE id=:id
        """), {"version": uuid4(), "id": job})
        migrate.upgrade(conn)
        assert conn.scalar(text("SELECT next_retrain_at = '2027-01-01 00:00:00+00' FROM forecast_jobs"))
        migrate.check(conn)


@pytest.mark.parametrize("corruption", [
    "UPDATE ev_schema_migrations SET sha256 = 'wrong' WHERE version=1",
    "INSERT INTO ev_schema_migrations VALUES (99, 'future.sql', 'future', now())",
    "DELETE FROM ev_schema_migrations WHERE version=1",
    "ALTER TABLE forecast_jobs DROP COLUMN options",
    "ALTER TABLE forecast_jobs ALTER COLUMN options TYPE text",
    "ALTER TABLE forecast_jobs ALTER COLUMN next_retrain_at TYPE timestamp",
])
def test_invalid_history_or_schema_stops_startup(isolated_db, corruption):
    _, engine = isolated_db
    with engine.begin() as conn:
        migrate.upgrade(conn)
        conn.exec_driver_sql(corruption)
    with pytest.raises(migrate.SchemaError), engine.begin() as conn:
        migrate.upgrade(conn)


def test_partial_baseline_is_not_treated_as_empty(isolated_db):
    _, engine = isolated_db
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE forecast_jobs")
    with pytest.raises(migrate.SchemaError, match="v0.2.3"), engine.begin() as conn:
        migrate.upgrade(conn)
    assert not inspect(engine).has_table(migrate.HISTORY)


@pytest.mark.parametrize("filename", ["docker-compose.yml", "docker-compose-deployment.yml"])
def test_workers_wait_for_upgraded_api(filename):
    with open(filename) as stream:
        services = yaml.safe_load(stream)["services"]
    assert "healthcheck" in services["orchestrator"]
    assert services["orchestrator"]["depends_on"]["db"]["condition"] == "service_healthy"
    for name in ("celery_worker", "forecast_training", "celery_beat"):
        assert services[name]["depends_on"]["orchestrator"]["condition"] == "service_healthy"
