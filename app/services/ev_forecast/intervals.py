"""Physical quantities for output windows [timestamp - step, timestamp)."""

import numpy as np
import pandas as pd


def interval_values(starts, ends, grid, step, *, rates_kw=None):
    """Integrate a piecewise-constant signal at arbitrary, possibly repeated ends.

    Unit weight gives mean connected vehicles. With per-connection kW the
    integral is kWh. An open connection contributes until the last grid time.
    Elapsed UTC nanoseconds keep both autumn clock hours distinct.
    """
    right = pd.DatetimeIndex(pd.to_datetime(grid, utc=True)).as_unit("ns").asi8
    width = pd.Timedelta(step).value
    if width <= 0:
        raise ValueError("Forecast step must be positive")
    starts = pd.DatetimeIndex(pd.to_datetime(starts, utc=True)).as_unit("ns")
    ends = pd.DatetimeIndex(pd.to_datetime(ends, utc=True)).as_unit("ns")
    valid = starts.notna() & (ends.isna() | (ends > starts))
    if not valid.any() or not len(right):
        return np.zeros(len(right), dtype=float)
    starts, ends = starts[valid], ends[valid]
    closed = ends.notna()
    weights = (
        np.ones(len(starts))
        if rates_kw is None
        else np.asarray(rates_kw, dtype=float)[valid]
    )
    if rates_kw is not None:
        weights = np.where(closed, weights, 0.0)
    events = np.r_[starts.asi8, ends[closed].asi8]
    changes = np.r_[weights, -weights[closed]]
    order = np.argsort(events)
    events = events[order]
    levels = changes[order].cumsum()
    scale = width if rates_kw is None else pd.Timedelta(hours=1).value
    areas = np.r_[0.0, np.cumsum(levels[:-1] * (np.diff(events) / scale))]

    def integral(at):
        index = np.searchsorted(events, at, side="right") - 1
        return np.where(
            index < 0,
            0.0,
            areas[index] + levels[index] * ((at - events[index]) / scale),
        )

    return np.maximum(0.0, np.round(integral(right) - integral(right - width), 10))
