"""Versioned PostgreSQL upgrades from the v0.2.3 schema, also used at API startup."""

import argparse
import hashlib
import logging
from pathlib import Path

from sqlalchemy import JSON, Connection, DateTime, Uuid, inspect, text

from app.models import Base

logger = logging.getLogger(__name__)
SQL_DIR = Path(__file__).with_name("migrations")
# Append only. Historical maintenance scripts in this directory are NOT migrations
# from v0.2.3. In particular, never discover SQL files by globbing the directory.
REVISIONS = (
    (1, "add_forecast_inputs.sql"),
    (2, "add_forecast_management.sql"),
)
HISTORY = "ev_schema_migrations"


class SchemaError(RuntimeError):
    """The installed schema is incompatible with this image."""


def _plan():
    plan = []
    for version, name in REVISIONS:
        sql = (SQL_DIR / name).read_text(encoding="utf-8")
        checksum = hashlib.sha256(sql.encode()).hexdigest()
        plan.append((version, name, checksum, sql))
    return plan


def _pending(conn: Connection, plan):
    installed = conn.exec_driver_sql(
        "SELECT version, filename, sha256 FROM public.ev_schema_migrations ORDER BY version"
    ).tuples().all()
    if installed != [entry[:3] for entry in plan[:len(installed)]]:
        raise SchemaError(
            "Database migration history differs from this image. "
            "Check the release and database before restarting. Do not edit migration history."
        )
    return plan[len(installed):]


def _validate(conn: Connection) -> None:
    # Catch a partial legacy install or drift even when history is up to date.
    columns = inspect(conn).get_multi_columns(
        schema="public", filter_names=list(Base.metadata.tables)
    )
    for name, table in Base.metadata.tables.items():
        present = {c["name"] for c in columns.get(("public", name), [])}
        missing = sorted(set(table.columns.keys()) - present)
        if missing:
            raise SchemaError(f"Incomplete public.{name}, missing columns {missing}")
    # IF NOT EXISTS can leave a pre-existing column of an incompatible type.
    jobs = {c["name"]: c for c in columns[("public", "forecast_jobs")]}
    points = {c["name"]: c for c in columns[("public", "ev_pilot_forecast_timeseries")]}
    for col in (jobs["options"], jobs["last_result"], jobs["legacy_config"], points["forecast_context"]):
        if not isinstance(col["type"], JSON):
            raise SchemaError(f"Expected JSON in {col['name']}")
    if not isinstance(jobs["active_version_id"]["type"], Uuid):
        raise SchemaError("Expected UUID in forecast_jobs.active_version_id")
    deadline = jobs["next_retrain_at"]["type"]
    if not isinstance(deadline, DateTime) or not deadline.timezone:
        raise SchemaError("Expected timestamptz in forecast_jobs.next_retrain_at")
    if not points["energy_kwh"]["nullable"]:
        raise SchemaError("Expected nullable ev_pilot_forecast_timeseries.energy_kwh")


def upgrade(conn: Connection) -> None:
    """Use the caller's transaction for the lock, all schema changes and history."""
    if not conn.in_transaction():
        raise SchemaError("Upgrade requires an explicit transaction")
    if conn.exec_driver_sql("SELECT current_schema()").scalar_one() != "public":
        raise SchemaError("EV Orchestrator requires public as the current PostgreSQL schema")
    conn.exec_driver_sql("SET LOCAL lock_timeout = '30s'")
    conn.exec_driver_sql(
        "SELECT pg_advisory_xact_lock(hashtext('ev-orchestrator'), hashtext('schema'))"
    )
    tables = set(inspect(conn).get_table_names(schema="public"))
    if HISTORY not in tables:
        if not tables.intersection(Base.metadata.tables):
            Base.metadata.create_all(bind=conn)
        elif not {"owners", "pilot", "forecast_jobs", "ev_pilot_forecast_timeseries"} <= tables:
            raise SchemaError("Incomplete database. Upgrade to the v0.2.3 schema first.")
        conn.exec_driver_sql("""
            CREATE TABLE public.ev_schema_migrations (
                version integer PRIMARY KEY,
                filename text UNIQUE NOT NULL,
                sha256 text NOT NULL,
                applied_at timestamptz NOT NULL DEFAULT now()
            )
        """)
    for version, name, checksum, sql in _pending(conn, _plan()):
        logger.info("Applying EV schema migration %s (%s)", version, name)
        conn.exec_driver_sql(sql, execution_options={"no_parameters": True})
        conn.execute(
            text("INSERT INTO public.ev_schema_migrations (version, filename, sha256) "
                 "VALUES (:version, :name, :checksum)"),
            {"version": version, "name": name, "checksum": checksum},
        )
    _validate(conn)


def check(conn: Connection) -> None:
    """Check migration history and required columns without modifying the database."""
    if conn.exec_driver_sql("SELECT current_schema()").scalar_one() != "public":
        raise SchemaError("EV Orchestrator requires public as the current PostgreSQL schema")
    if not inspect(conn).has_table(HISTORY, schema="public") or _pending(conn, _plan()):
        raise SchemaError("Database upgrade pending")
    _validate(conn)


def main() -> None:
    from app.db.session import engine

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Verify only, without applying SQL.")
    args = parser.parse_args()
    with engine.begin() as conn:
        if args.check:
            conn.exec_driver_sql("SET TRANSACTION READ ONLY")
            check(conn)
        else:
            upgrade(conn)
    print(f"EV schema revision {REVISIONS[-1][0]} OK")


if __name__ == "__main__":
    main()
