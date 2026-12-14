"""Bounded pilot imports. Existing sessions and station registrations are never edited."""

import csv
from datetime import datetime, timezone
import hashlib
import io
import math
from uuid import uuid4

import pandas as pd
from sqlalchemy import select

from app.models import Chargers, ChargingSessions
from .celery_pipeline import charging_sessions_to_forecast_df
from .evaluation import occupancy


def parse_time(text):
    stamp = datetime.fromisoformat(text.strip())
    if stamp.utcoffset() is None:
        raise ValueError("Each timestamp needs an explicit UTC offset")
    return stamp.astimezone(timezone.utc)


def bulk_history(db, pilot_id, content, confirmation=None):
    if len(content.encode()) > 8 * 1024 * 1024:
        raise ValueError("Use at most 8 MiB per import")
    digest = hashlib.sha256(content.encode()).hexdigest()
    if confirmation is not None and confirmation != digest:
        raise ValueError("The file changed. Preview the same file before importing")
    reader = csv.DictReader(io.StringIO(content.lstrip("\ufeff")), delimiter=";")
    required = {"id_charger", "start_time", "end_time", "energy_delivered_kwh"}
    if not required.issubset(reader.fieldnames or []):
        raise ValueError(
            "Use semicolons and the columns id_charger, start_time, end_time, energy_delivered_kwh"
        )
    chargers = {}
    for c in db.scalars(select(Chargers).filter_by(id_pilot=pilot_id)):
        chargers[c.name] = c.id if c.name not in chargers else None
    known = {
        (station, start): (end, energy)
        for station, start, end, energy in db.execute(
            select(
                ChargingSessions.id_charger,
                ChargingSessions.start_time,
                ChargingSessions.end_time,
                ChargingSessions.energy_delivered_kwh,
            )
            .join(Chargers, Chargers.id == ChargingSessions.id_charger)
            .filter(Chargers.id_pilot == pilot_id)
        )
    }
    rows, duplicates, errors, rejected = [], 0, [], 0
    cutoff = datetime.now(timezone.utc)
    for line, values in enumerate(reader, 2):
        if line > 50001:
            raise ValueError("Use at most 50,000 rows per import")
        try:
            station = chargers.get(values["id_charger"].strip())
            if not station:
                raise ValueError("Unknown or ambiguous charger name")
            start, end = (
                parse_time(values["start_time"]),
                parse_time(values["end_time"]),
            )
            energy = float(values["energy_delivered_kwh"].replace(",", "."))
            if not start < end <= cutoff or not math.isfinite(energy) or energy < 0:
                raise ValueError("Invalid interval or energy")
            charged = (
                parse_time(values["end_charging_time"])
                if values.get("end_charging_time")
                else None
            )
            if charged and not start <= charged <= end:
                raise ValueError("End of charging outside session")
            key = station, start
            if key in known:
                if known[key] != (end, energy):
                    raise ValueError("Conflicting session for this connection time")
                duplicates += 1
                continue
            known[key] = (end, energy)
            rows.append(
                dict(
                    id=uuid4(),
                    id_charger=station,
                    start_time=start,
                    end_time=end,
                    end_charging_time=charged,
                    duration=(end - start).total_seconds() / 3600,
                    energy_delivered_kwh=energy,
                    active=False,
                    forecasted_energy_kwh=0.0,
                    forecasted_energy_kwh_std=0.0,
                    forecasted_duration_hours=0.0,
                    forecasted_duration_hours_std=0.0,
                )
            )
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as exc:
            rejected += 1
            if len(errors) < 15:
                errors.append({"row": line, "reason": str(exc)[:120]})
    result = dict(
        digest=digest,
        accepted=len(rows),
        duplicates=duplicates,
        rejected=rejected,
        errors=errors,
        imported=0,
    )
    if confirmation and not rejected and rows:
        db.execute(ChargingSessions.__table__.insert(), rows)
        db.commit()
        result["imported"] = len(rows)
    return result


def describe_history(db, pilot):
    now = pd.Timestamp.now(tz="UTC")
    df = charging_sessions_to_forecast_df(db, pilot.id, as_of=now, include_open=True)
    if df.empty:
        return {"sessions": 0, "open": 0, "presence": [], "arrivals": []}
    start = pd.to_datetime(df.start_time, utc=True).dt.tz_convert(pilot.timezone_name)
    end = pd.to_datetime(df.end_time_connection, utc=True)
    last = max(start.max(), end.max()) if end.notna().any() else start.max()
    last = last.tz_convert("UTC")
    grid = pd.date_range(
        max(
            start.min().tz_convert("UTC").floor("15min"),
            last.floor("15min") - pd.Timedelta(days=14),
        ),
        last.floor("15min"),
        freq="15min",
        tz="UTC",
    )
    hist = pd.crosstab(start.dt.dayofweek, start.dt.hour).reindex(
        index=range(7), columns=range(24), fill_value=0
    )
    return dict(
        sessions=int(end.notna().sum()),
        open=int(end.isna().sum()),
        stations=int(df.station_id.nunique()),
        start=start.min().isoformat(),
        last=last.isoformat(),
        arrivals=hist.values.tolist(),
        presence=[
            dict(timestamp=t.isoformat(), actual=int(v))
            for t, v in zip(grid, occupancy(df, grid))
        ],
    )
