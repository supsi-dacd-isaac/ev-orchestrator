"""Validate the final job, including partial configuration updates."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfoNotFoundError
from fastapi import HTTPException
from .input_modes import validate_options
from .snapshots import get_snapshot


def check_job(db, pilot_id, kind, options, tz, freq, horizon):
    try:
        config = validate_options(kind, options, tz, freq, horizon)
        if config.snapshot_id:
            get_snapshot(db, pilot_id, config.snapshot_id, datetime.now(timezone.utc))
    except (ValueError, TypeError, ZoneInfoNotFoundError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
