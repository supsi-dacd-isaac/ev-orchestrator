"""Carry known live connections forward in memory to a future interval start."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite

from sqlalchemy import or_, select

from app.models import Actions, Chargers, ChargingSessions
from .input_modes import ForecastOptions


@dataclass
class Projection:
    ages: dict[str, list[float]]
    # Per vehicle, (hours projected, projected kWh) or None if power is unknown.
    energy: dict[str, list[tuple[float, float] | None]]
    summary: dict


def project_connections(db, pilot_id, at: datetime, origin: datetime, options: ForecastOptions):
    """Only read observations available at dispatch. Never write simulated sessions."""
    hours = (origin - at).total_seconds() / 3600
    fresh_since = at - timedelta(minutes=options.max_live_age_minutes or 15)
    latest = (
        select(Actions.id)
        .where(Actions.id_cs == ChargingSessions.id, Actions.current_time <= at)
        .order_by(Actions.current_time.desc(), Actions.id.desc())
        .limit(1).correlate(ChargingSessions).scalar_subquery()
    )
    rows = db.execute(
        select(ChargingSessions.id_charger, ChargingSessions.start_time,
               ChargingSessions.end_charging_time, Actions.current_time,
               Actions.current_power_kw, Actions.is_fully_charged)
        .join(Chargers, Chargers.id == ChargingSessions.id_charger)
        .outerjoin(Actions, Actions.id == latest)
        .where(Chargers.id_pilot == pilot_id, ChargingSessions.start_time <= at,
               or_(ChargingSessions.end_time.is_(None), ChargingSessions.end_time > at))
        .order_by(ChargingSessions.id)
    )
    ages, energy = defaultdict(list), defaultdict(list)
    counts = {"connection": 0, "last_update": 0, "finished": 0, "unknown": 0}
    kw = 0.0
    for charger, start, finished, stamp, power, full in rows:
        key = str(charger)
        ages[key].append((origin - start).total_seconds() / 3600)
        if full or (finished and finished <= at):
            source, power = "finished", 0.0
        elif (stamp is None or stamp < max(start, fresh_since)
              or power is None or not isfinite(power) or power < 0):
            source, power = "unknown", None
        else:
            # Charging updates report the preceding 15-minute average.
            source = "connection" if stamp == start else "last_update"
        counts[source] += 1
        energy[key].append(None if power is None else (hours, power * hours))
        if power is not None:
            kw += power
    total = sum(counts.values())
    known = total == 0 or total > counts["unknown"]
    return Projection(dict(ages), dict(energy), {
        "observed_at": at.isoformat(), "projected_until": origin.isoformat(),
        "minutes": hours * 60, "connections": total, "power_sources": counts,
        "known_power_kw": kw if known else None,
        "known_energy_kwh": kw * hours if known else None,
    })
