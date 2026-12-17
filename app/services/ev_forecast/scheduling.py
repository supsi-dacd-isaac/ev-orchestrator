"""Shared UTC clock rules for scheduled pilot forecasts and the management API."""

from datetime import datetime, timedelta, timezone


def clock_aligned(minutes: int) -> bool:
    """A cron step must repeat evenly across the hour or UTC day boundary."""
    return minutes > 0 and (
        60 % minutes == 0 or (minutes % 60 == 0 and 1440 % minutes == 0)
    )


def next_issue_estimate(minutes: int, now: datetime, last_at: str | None) -> datetime | None:
    if minutes <= 0:
        return None
    if clock_aligned(minutes):
        utc = now.astimezone(timezone.utc)
        midnight = utc.replace(hour=0, minute=0, second=0, microsecond=0)
        slot = (utc.hour * 60 + utc.minute) // minutes
        return midnight + timedelta(minutes=(slot + 1) * minutes)
    if last_at:
        return datetime.fromisoformat(last_at) + timedelta(minutes=minutes)
    return None
