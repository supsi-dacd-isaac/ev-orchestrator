"""Preview site registrations and import completed charging sessions atomically."""

from collections import defaultdict
import csv
from datetime import datetime, timezone
import hashlib
import io
import json
import math
from uuid import uuid4
from zoneinfo import ZoneInfo

import pandas as pd
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.models import Chargers, ChargingSessions, Pilot
from .celery_pipeline import charging_sessions_to_forecast_df, plug_count
from .evaluation import occupancy, session_energy


class StationEdit(BaseModel):
    """A CSV alias is resolved only against the target pilot."""

    model_config = ConfigDict(
        extra="forbid", str_strip_whitespace=True, allow_inf_nan=False
    )
    source: str = Field(min_length=1, max_length=255)
    name: str = Field(min_length=1, max_length=255)
    plugs: int | None = Field(default=None, ge=1, le=50000)
    nominal_power: float = Field(default=11, gt=0)
    type: str = Field(default="AC", min_length=1, max_length=50)


class Discovery(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    edits: list[StationEdit] = Field(default_factory=list, max_length=50000)
    latitude: float = Field(default=0, ge=-90, le=90)
    longitude: float = Field(default=0, ge=-180, le=180)


def parse_time(text):
    stamp = datetime.fromisoformat(text.strip())
    if stamp.utcoffset() is None:
        raise ValueError("Each timestamp needs an explicit UTC offset")
    return stamp.astimezone(timezone.utc)


def _session(values, now):
    source = values["id_charger"].strip()
    if not source or len(source) > 255 or "\x00" in source:
        raise ValueError("Use a charger name of 1 to 255 characters")
    start, end = parse_time(values["start_time"]), parse_time(values["end_time"])
    energy = float(values["energy_delivered_kwh"].replace(",", "."))
    if not start < end <= now or not math.isfinite(energy) or energy < 0:
        raise ValueError("Invalid interval or energy")
    charged = (
        parse_time(values["end_charging_time"])
        if values.get("end_charging_time")
        else None
    )
    if charged and not start <= charged <= end:
        raise ValueError("End of charging outside session")
    return source, start, end, energy, charged


def _peak(events):
    """Departures precede arrivals at the same instant, as in the forecast target."""
    active = peak = 0
    for _, delta in sorted(events):
        active += delta
        peak = max(peak, active)
    return peak


def _plan(pilot, registered, edits, events, days, zeroes, discovery, capacity):
    stations = []
    combined = []
    targets = set()
    for source in sorted(events):
        edit = edits.get(source) or StationEdit(source=source, name=source)
        if edit.name in targets:
            raise ValueError(
                "Two CSV identifiers point to the same charger. Assign distinct names."
            )
        targets.add(edit.name)
        c = registered.get(edit.name)
        peak = _peak(events[source])
        combined.extend(events[source])
        plugs = plug_count(c.plugs) if c else edit.plugs or peak
        if not c:
            capacity += plugs
        stations.append(
            dict(
                source=source,
                name=edit.name,
                existing_id=str(c.id) if c else None,
                sessions=len(events[source]) // 2,
                peak=peak,
                plugs=plugs,
                nominal_power=c.nominal_power if c else edit.nominal_power,
                type=c.type if c else edit.type,
            )
        )
    zone = ZoneInfo(pilot.timezone_name)
    first = min(combined)[0].astimezone(zone) if combined else None
    last = max(combined)[0].astimezone(zone) if combined else None
    return dict(
        stations=stations,
        registered=sorted(name for name, c in registered.items() if c),
        capacity=capacity,
        peak=_peak(combined),
        first=first.isoformat() if first else None,
        last=last.isoformat() if last else None,
        zero_energy=zeroes,
        days_with_arrivals=len(days),
        span_days=(last.date() - first.date()).days + 1 if first else 0,
        latitude=discovery.latitude,
        longitude=discovery.longitude,
    )


def bulk_history(
    db, pilot_id, content, confirmation=None, discovery: Discovery | None = None
):
    if len(content.encode()) > 8 * 1024 * 1024:
        raise ValueError("Use at most 8 MiB per import")
    digest = hashlib.sha256(content.encode()).hexdigest()
    reader = csv.DictReader(
        io.StringIO(content.lstrip("\ufeff")), delimiter=";", strict=True
    )
    required = {"id_charger", "start_time", "end_time", "energy_delivered_kwh"}
    header = reader.fieldnames or []
    if not required.issubset(header) or len(set(header)) != len(header):
        raise ValueError(
            "Use semicolons and the columns id_charger, start_time, end_time, energy_delivered_kwh"
        )
    pilot = db.get(Pilot, pilot_id)
    zone = ZoneInfo(pilot.timezone_name)
    edits = {e.source: e for e in discovery.edits} if discovery else {}
    if discovery and len(edits) != len(discovery.edits):
        raise ValueError("Each charger may have only one mapping")
    registered = {}
    registered_capacity = 0
    for c in db.scalars(select(Chargers).filter_by(id_pilot=pilot_id)):
        registered_capacity += plug_count(c.plugs)
        registered[c.name] = c if c.name not in registered else None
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
    new_ids = {}
    events = defaultdict(list)
    days, seen, zeroes = set(), set(), 0
    for line, values in enumerate(reader, 2):
        if line > 50001:
            raise ValueError("Use at most 50,000 rows per import")
        try:
            if None in values:
                raise ValueError("Too many columns")
            source, start, end, energy, charged = _session(values, cutoff)
            name = edits[source].name if source in edits else source
            if "\x00" in name or (source in edits and "\x00" in edits[source].type):
                raise ValueError("Invalid charger details")
            c = registered.get(name)
            if c is None and (not discovery or name in registered):
                raise ValueError("Unknown or ambiguous charger name")
            station = c.id if c else new_ids.setdefault(name, uuid4())
            key = station, start
            if key in known and known[key] != (end, energy):
                raise ValueError("Conflicting session for this connection time")
            if discovery and (source, start) not in seen:
                seen.add((source, start))
                events[source].extend([(start, 1), (end, -1)])
                days.add(start.astimezone(zone).date())
                zeroes += int(energy == 0)
            if key in known:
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
        accepted=len(rows),
        duplicates=duplicates,
        rejected=rejected,
        errors=errors,
        imported=0,
        created=0,
    )
    if discovery:
        if edits.keys() - events.keys() and not rejected:
            raise ValueError("A mapping references a charger absent from this file")
        plan = _plan(
            pilot,
            registered,
            edits,
            events,
            days,
            zeroes,
            discovery,
            registered_capacity,
        )
        result["plan"] = plan
        # Bind confirmation to the target, mapping, registration state and review counts.
        # New IDs are deliberately allocated per request and never included here.
        digest = hashlib.sha256(
            json.dumps(
                [
                    str(pilot_id),
                    str(pilot.id_owner),
                    pilot.timezone_name,
                    digest,
                    result,
                ],
                sort_keys=True,
                allow_nan=False,
            ).encode()
        ).hexdigest()
    result["digest"] = digest
    if confirmation is not None and confirmation != digest:
        raise ValueError(
            "The file or import plan changed. Preview it again before importing."
        )
    if confirmation and not rejected and rows:
        if discovery and new_ids:
            for item in plan["stations"]:
                if item["existing_id"]:
                    continue
                db.add(
                    Chargers(
                        id=new_ids[item["name"]],
                        name=item["name"],
                        id_pilot=pilot_id,
                        id_owner=pilot.id_owner,
                        type=item["type"],
                        latitude=discovery.latitude,
                        longitude=discovery.longitude,
                        nominal_power=item["nominal_power"],
                        plugs=str(item["plugs"]),
                    )
                )
            db.flush()
            result["created"] = len(new_ids)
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
            dict(timestamp=t.isoformat(), actual=float(v), estimated_energy_kWh=kwh)
            for t, v, kwh in zip(grid, occupancy(df, grid), session_energy(df, grid))
        ],
    )
