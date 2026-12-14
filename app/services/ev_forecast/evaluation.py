"""Historical occupancy replay. Never dispatch a policy or publish evaluation data."""

import gzip
import json
import time

import numpy as np
import pandas as pd

from . import celery_pipeline as pipeline
from .site_calendar import SiteCalendar


def occupancy(df, grid):
    """Instantaneous occupancy, with a departure at t excluded from the count."""
    start = pd.DatetimeIndex(pd.to_datetime(df.start_time, utc=True)).sort_values()
    end = (
        pd.DatetimeIndex(pd.to_datetime(df.end_time_connection, utc=True))
        .dropna()
        .sort_values()
    )
    return start.searchsorted(grid, side="right") - end.searchsorted(grid, side="right")


def score(actual, forecast, quantiles):
    error = forecast - actual
    metrics = {"n": len(error)}
    if not len(error):
        return metrics
    metrics.update(
        mae=float(np.abs(error).mean()),
        rmse=float(np.sqrt(np.mean(error**2))),
        bias=float(error.mean()),
    )
    if quantiles:
        losses = []
        for level, q in quantiles.items():
            diff = actual - q
            losses.append(np.maximum(level * diff, (level - 1) * diff))
        metrics["pinball"] = float(np.mean(losses))
        metrics["coverage80"] = float(
            np.mean((actual >= quantiles[0.1]) & (actual <= quantiles[0.9]))
        )
    return metrics


def evaluate(db, job, config, progress):
    start, end = (pd.Timestamp(config[k]).tz_convert("UTC") for k in ("start", "end"))
    step = pd.Timedelta(job.freq)
    origins = pd.date_range(
        start,
        end - step * job.horizon,
        freq=pd.Timedelta(minutes=config["stride_minutes"]),
    )
    if not len(origins) or len(origins) > 384 or len(origins) * job.horizon > 40000:
        raise ValueError("Use 1–384 origins and at most 40,000 points per evaluation")
    actuals = pipeline.charging_sessions_to_forecast_df(
        db, job.id_pilot, as_of=end.to_pydatetime(), include_open=True
    )
    if actuals.empty or actuals.start_time.min() > start:
        raise ValueError("No observed site history at the first issue")
    model = None
    if job.kind != "timestral":
        model, _ = pipeline._ensure_model(db, job, as_of=start.to_pydatetime())
        if model is None:
            raise ValueError("The fitted version is unavailable at this issue")
    calendar = SiteCalendar(job.options.get("calendar"), job.timezone)
    frames, latency = [], []
    for i, origin in enumerate(origins):
        tick = time.monotonic()
        pred = pipeline.run_forecast_job(
            db, job, issue_time=origin.to_pydatetime(), replay=True, candidate=model
        )
        latency.append(time.monotonic() - tick)
        if isinstance(pred, dict):
            raise ValueError(pred.get("reason", "Prediction unavailable"))
        expected = pd.date_range(origin + step, periods=job.horizon, freq=step)
        if not pd.DatetimeIndex(pred.time).tz_convert("UTC").equals(expected):
            raise ValueError("Forecast step alignment failed")
        frames.append(pred.reset_index(drop=True))
        if i % 8 == 0:
            progress(i + 1, len(origins))

    frame = pd.concat(frames, ignore_index=True)
    times = pd.DatetimeIndex(frame.time).tz_convert(job.timezone)
    truth = occupancy(actuals, times)
    point = frame.presence.to_numpy(dtype=float)
    qs = {
        float(c[10:]): frame[c].to_numpy(dtype=float)
        for c in frame
        if c.startswith("presence_q")
    }
    if any(not np.isfinite(v).all() for v in [point, *qs.values()]):
        raise ValueError("Forecast contains non-finite values")
    features = calendar.features(times)
    minutes = np.tile(np.arange(1, job.horizon + 1), len(origins)) * (
        step / pd.Timedelta(minutes=1)
    )
    groups = {
        "all": np.ones(len(point), bool),
        "weekday": times.dayofweek < 5,
        "weekend": times.dayofweek >= 5,
        "public_holiday": features.public_holiday.to_numpy() == 1,
        "school_holiday": features.school_holiday.to_numpy() == 1,
        "0–1 h": minutes <= 60,
        "1–6 h": (minutes > 60) & (minutes <= 360),
        "6–12 h": (minutes > 360) & (minutes <= 720),
        "12–24 h": (minutes > 720) & (minutes <= 1440),
        ">24 h": minutes > 1440,
    }

    def measure(mask):
        return score(
            truth[mask], point[mask], {q: values[mask] for q, values in qs.items()}
        )

    summary = {
        "metrics": {name: measure(mask) for name, mask in groups.items()},
        "by_step": [measure(slice(i, None, job.horizon)) for i in range(job.horizon)],
        "origins": [t.isoformat() for t in origins],
        "cpu_inference_seconds_median": float(np.median(latency)),
        "context": "Historical event replay. Intervals without recorded connections count as zero.",
    }
    data = {
        "actual": truth.tolist(),
        "forecast": point.tolist(),
        "quantiles": {str(k): v.tolist() for k, v in qs.items()},
    }
    return summary, gzip.compress(json.dumps(data, allow_nan=False).encode())


def series(run, index):
    origin = pd.Timestamp(run.summary["origins"][index])
    job = run.config["job"]
    data = json.loads(gzip.decompress(run.data))
    n = job["horizon"]
    step = pd.Timedelta(job["freq"])
    quantiles = data["quantiles"]
    return [
        {
            "timestamp": (origin + (i + 1) * step).isoformat(),
            "actual": data["actual"][j],
            "forecast": data["forecast"][j],
            "low": quantiles["0.1"][j] if quantiles else None,
            "high": quantiles["0.9"][j] if quantiles else None,
            "quantiles": {k: v[j] for k, v in quantiles.items()},
        }
        for i in range(n)
        for j in [index * n + i]
    ]
