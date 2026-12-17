"""Site-specific inputs for forecast-only jobs. No code here calls a charging policy."""
from typing import Annotated, Literal
from uuid import UUID
from .scheduling import DEFAULT_PERSISTENCE
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter

KINDS = {"reg", "reg_prob", "sim", "timestral"}
StatisticsResolution = Annotated[Literal[15, 30, 60, 120], Field(description="Local profile bin in minutes")]
_resolution = TypeAdapter(StatisticsResolution)


def statistics_minutes(value: int) -> int:
    """Use the same supported widths for jobs and direct model construction."""
    return _resolution.validate_python(value)


class TreeOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    n_estimators: int = Field(default=100, ge=1, le=500)
    num_leaves: int = Field(default=31, ge=2, le=128)
    learning_rate: float = Field(default=0.1, gt=0, le=1)


class ForecastOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input_mode: Literal["live", "calendar_only"] = "live"
    snapshot_id: UUID | None = None
    calendar: dict | None = None
    use_connection_ages: bool = False
    statistics_resolution_minutes: StatisticsResolution = 15
    regression: TreeOptions | None = None
    retrain_days: int | None = Field(default=None, ge=1, le=365)
    issue_lead_minutes: int = Field(default=0, strict=True, ge=0, le=1440)
    live_persistence_minutes: int = Field(default=DEFAULT_PERSISTENCE, strict=True, ge=0, le=1440)
    live_valid_at: AwareDatetime | None = None
    max_live_age_minutes: int | None = Field(default=None, gt=0)
    on_stale: Literal["skip", "calendar_only"] = "skip"
    fallback_kind: Literal["reg", "reg_prob", "sim"] | None = None
    capacity: int | None = Field(default=None, ge=0)
    timestral_size: Literal[123, 209] = 123
    history_weeks: Literal[2, 4, 8, 12] = 12
    timestral_calendar: bool = True


def validate_options(kind, options, timezone, freq="15min", horizon=None):
    from .site_calendar import SiteCalendar
    ZoneInfo(timezone)
    step = pd.Timedelta(freq)
    if pd.isna(step) or step <= pd.Timedelta(0) or (horizon is not None and horizon < 1):
        raise ValueError("Forecast frequency and horizon must be positive")
    if kind not in KINDS:
        raise ValueError(f"Unsupported model {kind}")
    o = ForecastOptions.model_validate(options or {})
    if o.calendar is not None:
        SiteCalendar(o.calendar, timezone)
    if o.input_mode == "calendar_only" or o.on_stale == "calendar_only":
        if o.snapshot_id is None:
            raise ValueError("calendar_only requires an immutable pilot snapshot_id")
    if kind == "timestral":
        if o.input_mode == "calendar_only":
            raise ValueError("Timestral requires a live presence history")
        if pd.Timedelta(freq) != pd.Timedelta(minutes=15) or horizon not in (None, 96):
            raise ValueError("This Timestral configuration supports 15min and 96 steps")
        if o.on_stale == "calendar_only" and not o.fallback_kind:
            raise ValueError("Choose an explicit calendar fallback model for Timestral")
    if o.on_stale == "calendar_only" and not o.max_live_age_minutes:
        raise ValueError("Set max_live_age_minutes to enable stale-feed fallback")
    return o


def effective_mode(kind, options, issue):
    if options.input_mode == "calendar_only":
        return kind, "calendar_only", "scheduled"
    if options.max_live_age_minutes is not None:
        mark = options.live_valid_at
        age = None if mark is None else (issue - mark).total_seconds() / 60
        if age is None or not 0 <= age <= options.max_live_age_minutes:
            if options.on_stale == "calendar_only":
                return options.fallback_kind or kind, "calendar_only", "stale_live_feed"
            return kind, None, "stale_live_feed"
    return kind, "live", "scheduled"


def age_counts(starts, ends, grid):
    """Counts of active connections aged <1 h, 1–4 h and >=4 h at each instant."""
    starts = pd.DatetimeIndex(pd.to_datetime(starts, utc=True))
    ends = pd.DatetimeIndex(pd.to_datetime(ends, utc=True))
    cols = {}
    for lower, upper, key in [(0, 1, "age_lt1h"), (1, 4, "age_1to4h"), (4, None, "age_ge4h")]:
        enter = starts + pd.Timedelta(hours=lower)
        leave = ends
        if upper is not None:
            bound = starts + pd.Timedelta(hours=upper)
            leave = ends.where(ends.notna() & (ends < bound), bound)
        valid = enter.notna() & (leave.isna() | (leave > enter))
        inc = enter[valid].sort_values().searchsorted(grid, side="right")
        dec = leave[valid & leave.notna()].sort_values().searchsorted(grid, side="right")
        cols[key] = inc - dec
    return cols


def frozen_profile(issue, target, history, statistics_resolution_minutes=15):
    """Mean occupancy for the target's weekday/slot, using history only through issue."""
    def codes(index):
        minute = index.hour * 60 + index.minute
        return (index.dayofweek * 1440 + minute // statistics_resolution_minutes).to_numpy(dtype=np.int64)
    def seconds(index):
        return index.to_numpy(dtype="datetime64[s]").astype(np.int64)
    group = codes(history.index)
    scale = 10**10
    keys = group * scale + seconds(history.index)
    order = keys.argsort()
    keys = keys[order]
    sums = np.r_[0., np.cumsum(history.to_numpy(dtype=float)[order])]
    g = codes(target)
    left = np.searchsorted(keys, g * scale - 2_000_000_000)
    cutoff = seconds(issue)
    width = pd.Timedelta(minutes=statistics_resolution_minutes)
    if len(history) > 1 and width > history.index[1] - history.index[0]:
        # Do not bias an hourly profile with just the first quarter of the
        # current hour. Apply the same boundary at the frozen export's tail.
        def bin_start(index):
            local = index.tz_convert(history.index.tz)
            return seconds(local.floor(width, ambiguous=True, nonexistent="shift_forward"))
        cutoff = np.minimum(bin_start(issue), bin_start(history.index[-1:])) - 1
    right = np.searchsorted(keys, g * scale + cutoff, side="right")
    return np.divide(sums[right]-sums[left], right-left, out=np.full(len(issue), np.nan), where=right>left)
