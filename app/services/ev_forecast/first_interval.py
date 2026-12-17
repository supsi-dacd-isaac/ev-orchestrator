"""Replace the elapsed share of the first live forecast with site observations."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from math import fsum, isfinite

from sqlalchemy import or_, select

from app.models import Actions, Chargers, ChargingSessions, EvPilotForecastTimeseries


@dataclass
class _Meter:
    """Exact kWh since the interval start, including known idle periods."""

    start: datetime
    deltas: dict[datetime, float]
    finished: datetime | None

    def through(self, at: datetime) -> tuple[datetime, float]:
        if at <= self.start:
            return at, 0.0
        if self.finished is not None and at >= self.finished:
            return at, self.deltas[self.finished]
        if at in self.deltas:
            return at, self.deltas[at]
        # A missing counter is not zero. Stop at the previous known reading.
        stamp = max((t for t in self.deltas if t < at), default=self.start)
        return stamp, self.deltas.get(stamp, 0.0)


def _meter(session, readings, origin, cutoff):
    start = max(session.start_time, origin)
    finished = session.end_charging_time
    if finished is not None and finished <= origin:
        return _Meter(start, {start: 0.0}, start)

    # Only timestamped cumulative readings can establish a delta. The live
    # session total can be newer than the cutoff, even when replaying events.
    samples = {}
    for stamp, value, full in readings:
        if stamp < start and full and stamp >= session.start_time:
            return _Meter(start, {start: 0.0}, start)
        if stamp < start or (session.end_time and stamp > session.end_time):
            continue
        samples[stamp] = value
        if full and (finished is None or stamp < finished):
            finished = stamp
    last = session.end_time or session.last_event_time
    if last and start <= last <= cutoff:
        samples[last] = session.energy_delivered_kwh
    if session.start_time >= origin:
        samples[start] = 0.0
    if start not in samples:
        return _Meter(start, {}, None)

    deltas = {}
    previous = 0.0
    for stamp, value in sorted(samples.items()):
        if not isfinite(value) or value < previous:
            break  # a reset or corrupt reading invalidates subsequent deltas
        previous = value
        deltas[stamp] = value - samples[start]
        if stamp == session.end_time or (finished and stamp >= finished):
            return _Meter(start, deltas, stamp)
    return _Meter(start, deltas, None)


def _common_energy(meters, cutoff):
    """Find the latest time covered by every session that overlaps the prefix."""
    while True:
        results = [meter.through(cutoff) for meter in meters]
        earlier = min((stamp for stamp, _ in results), default=cutoff)
        if earlier == cutoff:
            return cutoff, fsum(value for _, value in results)
        cutoff = earlier


def observe(db, pilot_id, origin, cutoff, *, energy):
    """Read [origin, cutoff) once, before inference. Include unplugged vehicles."""
    s = ChargingSessions
    sessions = db.execute(
        select(s.id, s.start_time, s.end_time, s.end_charging_time, s.last_event_time,
               s.energy_delivered_kwh)
        .join(Chargers, Chargers.id == s.id_charger)
        .where(Chargers.id_pilot == pilot_id, s.start_time < cutoff,
               or_(s.end_time.is_(None), s.end_time > origin))
    ).all()
    vehicle_seconds = fsum(
        max(0.0, (min(row.end_time or cutoff, cutoff) - max(row.start_time, origin)).total_seconds())
        for row in sessions
    )
    info = {
        "observed_until": cutoff.isoformat(),
        "observed_minutes": (cutoff - origin).total_seconds() / 60,
        "vehicle_minutes": vehicle_seconds / 60,
    }
    if energy:
        readings = defaultdict(list)
        if sessions:
            for key, stamp, kwh, full in db.execute(
                select(Actions.id_cs, Actions.current_time, Actions.energy_delivered_kwh,
                       Actions.is_fully_charged)
                .where(Actions.id_cs.in_([row.id for row in sessions]),
                       Actions.current_time <= cutoff,
                       or_(Actions.current_time >= origin, Actions.is_fully_charged.is_(True)))
                .order_by(Actions.current_time, Actions.id)
            ):
                readings[key].append((stamp, kwh, full))
        meters = [_meter(row, readings[row.id], origin, cutoff) for row in sessions]
        through, kwh = _common_energy(meters, cutoff)
        info.update(
            energy_observed_until=through.isoformat() if through > origin else None,
            energy_observed_minutes=(through - origin).total_seconds() / 60,
            measured_energy_kwh=kwh if through > origin else None,
        )
    return info


def combine(point: EvPilotForecastTimeseries, capacity: int) -> None:
    """Apply the same positive affine map to the point and every quantile."""
    info = point.forecast_context.get("first_interval")
    if not info:
        return
    minutes = (point.forecast_time - point.origin_time).total_seconds() / 60
    observed = info["observed_minutes"]
    if not 0 < observed < minutes:
        raise ValueError("First interval observations must end inside the interval")

    def occupancy(value):
        total = info["vehicle_minutes"] + value * (minutes - observed)
        return min(capacity, max(0.0, total / minutes))

    def energy(value):
        measured = info["measured_energy_kwh"]
        if measured is None:
            return value
        return measured + max(0.0, value) * (minutes - info["energy_observed_minutes"]) / minutes

    point.presence = occupancy(point.presence)
    if point.energy_kwh is not None:
        point.energy_kwh = energy(point.energy_kwh)
    if point.quantiles_json:
        for key, value in point.quantiles_json.items():
            if key.startswith("presence_q"):
                point.quantiles_json[key] = occupancy(value)
            elif key.startswith("energy_q") and point.energy_kwh is not None:
                point.quantiles_json[key] = energy(value)
