"""Validate the final job, including partial configuration updates."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfoNotFoundError
from fastapi import HTTPException
from .input_modes import validate_options
from .snapshots import get_snapshot
from .scheduling import validate_timing
import pandas as pd


def check_job(db, pilot_id, kind, options, tz, freq, horizon, period=None, sim_dt_hours=None):
    try:
        config = validate_options(kind, options, tz, freq, horizon)
        if period is not None and config.issue_lead_minutes:
            step = (sim_dt_hours or 0) * 60 if kind == "sim" else pd.Timedelta(freq).total_seconds() / 60
            validate_timing(period, step, options)
        if config.snapshot_id:
            get_snapshot(db, pilot_id, config.snapshot_id, datetime.now(timezone.utc))
    except (ValueError, TypeError, ZoneInfoNotFoundError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


def protect_version(row, changes):
    """A generic configuration edit must never mutate a promoted model in place."""
    if row.active_version_id is None:
        return
    for key, value in changes.items():
        if key in {"predict_periodicity_minutes", "enabled"}:
            continue
        if getattr(row, key) != value:
            raise HTTPException(409, "Train and activate a new version before changing these model settings")
