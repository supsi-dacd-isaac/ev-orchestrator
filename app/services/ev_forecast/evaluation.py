"""Historical forecast replay. Never dispatch a policy or publish evaluation data."""

import gzip
import json
import time

import numpy as np
import pandas as pd

from . import celery_pipeline as pipeline
from .site_calendar import SiteCalendar
from .intervals import interval_values


def occupancy(df, grid, step=pd.Timedelta(minutes=15)):
    """Time-weighted occupancy over each preceding interval, including partial visits."""
    return interval_values(df.start_time, df.end_time_connection, grid, step)


def session_energy(df, grid, step=pd.Timedelta(minutes=15)):
    """Allocate completed kWh like the regression target. Open visits hide the total."""
    starts = pd.to_datetime(df.start_time, utc=True)
    ends = pd.to_datetime(df.end_time_connection, utc=True)
    hours = (ends - starts).dt.total_seconds() / 3600
    rates = df["energy (kWh)"].astype(float) / hours.where(hours > 0)
    values = interval_values(starts, ends, grid, step, rates_kw=rates)
    # Do not show partial totals as a measured zero or use future departures.
    unknown = ends.isna()
    if unknown.any():
        pending = interval_values(starts[unknown], ends[unknown], grid, step)
        return [None if missing else float(v) for missing, v in zip(pending, values)]
    return values.tolist()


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
        # For diagnostic backtests the fixed fit may be newer than the first
        # issue. Only the artifact lookup uses its training cutoff. Historical
        # features below still use the original issue times.
        fit_time = max(start, pd.Timestamp(config.get("training_cutoff", start)))
        model, _ = pipeline._ensure_model(db, job, as_of=fit_time.to_pydatetime())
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
    truth = occupancy(actuals, times, step)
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
        "estimated_energy_kWh": session_energy(actuals, times, step),
    }
    if "energy_consumed" in frame:
        data["energy_kWh"] = frame.energy_consumed.to_list()
        data["energy_quantiles"] = {
            key.removeprefix("energy_q"): frame[key].to_list()
            for key in frame if key.startswith("energy_q")
        }
    return summary, gzip.compress(json.dumps(data, allow_nan=False).encode())


def series(run, index):
    origin = pd.Timestamp(run.summary["origins"][index])
    job = run.config["job"]
    data = json.loads(gzip.decompress(run.data))
    n = job["horizon"]
    step = pd.Timedelta(job["freq"])
    quantiles = data["quantiles"]
    # Older saved runs contain occupancy only. Never replay implicitly on read.
    energy = data.get("energy_kWh")
    estimated = data.get("estimated_energy_kWh")
    energy_q = data.get("energy_quantiles", {})
    return [
        {
            "timestamp": (origin + (i + 1) * step).isoformat(),
            "actual": data["actual"][j],
            "forecast": data["forecast"][j],
            "low": quantiles["0.1"][j] if quantiles else None,
            "high": quantiles["0.9"][j] if quantiles else None,
            "quantiles": {k: v[j] for k, v in quantiles.items()},
            "energy_kWh": energy[j] if energy is not None else None,
            "estimated_energy_kWh": estimated[j] if estimated is not None else None,
            "energy_quantiles": {k: v[j] for k, v in energy_q.items()} or None,
        }
        for i in range(n)
        for j in [index * n + i]
    ]
