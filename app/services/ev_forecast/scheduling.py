"""UTC clock rules shared by Beat, the inference worker and the management API."""

from datetime import datetime, timedelta, timezone

DEFAULT_PERSISTENCE = 15


def timing_options(options: dict | None) -> dict[str, int]:
    opts = options or {}
    return {
        "issue_lead_minutes": opts.get("issue_lead_minutes", 0),
        "live_persistence_minutes": opts.get("live_persistence_minutes", DEFAULT_PERSISTENCE),
    }


def clock_aligned(minutes: int) -> bool:
    """A cron step must repeat evenly across the hour or UTC day boundary."""
    return minutes > 0 and (
        60 % minutes == 0 or (minutes % 60 == 0 and 1440 % minutes == 0)
    )


def validate_timing(period, step_minutes, options):
    lead = timing_options(options)["issue_lead_minutes"]
    if not lead:
        return
    if not clock_aligned(period) or not step_minutes or step_minutes <= 0 or period % step_minutes:
        raise ValueError("Advance scheduling requires a clock-aligned issue interval "
                         "that is a multiple of the forecast step.")
    if (options.get("input_mode", "live") == "live"
            and lead > timing_options(options)["live_persistence_minutes"]
            and options.get("on_stale") != "calendar_only"):
        raise ValueError("The lead exceeds live persistence. Reduce the lead or configure a calendar fallback.")


def scheduled_origin(minutes: int, sent_at: datetime, lead: int) -> datetime:
    """Interval start for the last dispatch slot. Subtract lead for its dispatch time."""
    shifted = sent_at.astimezone(timezone.utc) + timedelta(minutes=lead)
    offset = (shifted.hour * 60 + shifted.minute) % minutes
    return shifted.replace(second=0, microsecond=0) - timedelta(minutes=offset)


def next_issue_estimate(minutes: int, now: datetime, last_at: str | None, lead: int = 0) -> datetime | None:
    if minutes <= 0:
        return None
    if clock_aligned(minutes):
        return scheduled_origin(minutes, now, lead) + timedelta(minutes=minutes - lead)
    if last_at:
        return datetime.fromisoformat(last_at) + timedelta(minutes=minutes)
    return None
