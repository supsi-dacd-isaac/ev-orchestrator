from datetime import datetime, timezone
import gzip
from io import BytesIO
from uuid import uuid4
import pandas as pd
from sqlalchemy.orm import defer
from app.models import ForecastHistorySnapshot


def make_snapshot(db, pilot_id, data_through):
    from .celery_pipeline import charging_sessions_to_forecast_df
    now = datetime.now(timezone.utc)
    if data_through.tzinfo is None or data_through > now:
        raise ValueError("data_through requires a timezone and cannot be in the future")
    data = charging_sessions_to_forecast_df(db, pilot_id, as_of=data_through)
    if data.empty:
        raise ValueError("No completed sessions in this export")
    row = ForecastHistorySnapshot(id=uuid4(), id_pilot=pilot_id, created_at=now,
                                  data_through=data_through, sessions=len(data),
                                  payload=gzip.compress(data.to_csv(index=False).encode()))
    db.add(row)
    db.commit()
    return row


def get_snapshot(db, pilot_id, snapshot_id, issue):
    row = db.query(ForecastHistorySnapshot).options(defer(ForecastHistorySnapshot.payload)).filter(
        ForecastHistorySnapshot.id == snapshot_id,
        ForecastHistorySnapshot.id_pilot == pilot_id,
    ).first()
    if row is None or max(row.created_at, row.data_through) > issue:
        raise ValueError("Pilot export missing or unavailable at forecast issue")
    return row


def decode_snapshot(row):
    d = pd.read_csv(BytesIO(row.payload), compression="gzip", dtype={"station_id": str})
    for name in ("start_time", "end_time_connection"):
        d[name] = pd.to_datetime(d[name], utc=True, format="mixed")
    if len(d) != row.sessions or not (d.end_time_connection <= row.data_through).all():
        raise ValueError("Invalid export bounds")
    return d
