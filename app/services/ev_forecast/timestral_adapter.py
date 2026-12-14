"""CPU inference with Timestral 1.0.0 and operator-prepared local weights."""

import os
from functools import lru_cache
from numbers import Integral
from pathlib import Path
from threading import Lock

import numpy as np
import pandas as pd


_HORIZON = 96
_STEP = pd.Timedelta(minutes=15)
_MAX_CONTEXT = 32768
_QUANTILES = (0.01, *(i / 100 for i in range(5, 100, 5)), 0.99)
_MODEL_LOAD_LOCK = Lock()


def get_timestral_weights_dir(size: int) -> Path:
    """Resolve a checkpoint under the configured EV_TIMESTRAL_WEIGHTS_DIR root."""
    if not isinstance(size, Integral) or size not in (123, 209):
        raise ValueError("Timestral size must be 123 or 209")
    root = os.environ.get("EV_TIMESTRAL_WEIGHTS_DIR", "").strip()
    if not root:
        raise RuntimeError("Set EV_TIMESTRAL_WEIGHTS_DIR to the prepared Timestral weights root")
    return Path(root).expanduser().resolve() / str(size)


@lru_cache(maxsize=2)
def _load_model(weights_dir: Path, _process_id: int):
    for filename in ("config.json", "model.safetensors"):
        if not (weights_dir / filename).is_file():
            raise FileNotFoundError(f"Missing Timestral file {weights_dir / filename}")

    try:
        from timestral import TimestralForecaster
    except ImportError as exc:
        raise RuntimeError("Install the optional Timestral runtime and its dependencies") from exc

    return TimestralForecaster.from_pretrained(weights_dir, device="cpu", local_files_only=True)


def _finite_values(data: pd.Series | pd.DataFrame, name: str) -> np.ndarray:
    if np.iscomplexobj(data.to_numpy()):
        raise ValueError(f"{name} must contain finite real numbers")
    try:
        values = data.to_numpy(dtype=np.float32, copy=True, na_value=np.nan)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must contain finite real numbers") from exc
    if not np.isfinite(values).all():
        raise ValueError(f"{name} must contain finite real numbers")
    return values


def forecast_timestral(
    history: pd.Series,
    future_index: pd.DatetimeIndex,
    *,
    weights_dir: Path,
    calendar_features: pd.DataFrame | None = None,
    capacity: int,
    current_occupancy: int | None = None,
) -> pd.DataFrame:
    """Forecast the 96 quarter hours following the issue at the end of history.

    History holds observed occupancy, through and including the issue. Numeric
    calendar covariates must cover the same timestamps in order, then the entire
    future grid. The point forecast rounds the median and applies the live count
    as a floor at the first step. Every output is bounded by zero and capacity.
    """
    if isinstance(capacity, bool) or not isinstance(capacity, Integral) or capacity < 0:
        raise ValueError("Timestral capacity must be a nonnegative integer")
    if current_occupancy is not None and (
        isinstance(current_occupancy, bool)
        or not isinstance(current_occupancy, Integral)
        or current_occupancy < 0
    ):
        raise ValueError("Current occupancy must be a nonnegative integer")

    if not isinstance(history, pd.Series) or not 1 <= len(history) <= _MAX_CONTEXT:
        raise ValueError(f"Timestral history must contain 1 to {_MAX_CONTEXT} observations")
    history_index = history.index
    if not isinstance(history_index, pd.DatetimeIndex) or history_index.tz is None or history_index.hasnans:
        raise ValueError("Timestral history must have a timezone-aware timestamp index")
    if not ((history_index[1:] - history_index[:-1]) == _STEP).all():
        raise ValueError("Timestral history must be on a continuous 15-minute grid")

    if not isinstance(future_index, pd.DatetimeIndex) or future_index.tz is None or len(future_index) != _HORIZON:
        raise ValueError("Timestral requires 96 timezone-aware forecast timestamps")
    expected_future = pd.date_range(history_index[-1] + _STEP, periods=_HORIZON, freq=_STEP)
    if not (future_index == expected_future).all():
        raise ValueError("Forecast timestamps must start one step after history on the 15-minute grid")

    context = _finite_values(history, "Timestral history")[None, :]
    if (context < 0).any():
        raise ValueError("Timestral history cannot contain negative occupancy")

    covariates = None
    if calendar_features is not None:
        full_index = history_index.append(future_index.tz_convert(history_index.tz))
        if (
            not isinstance(calendar_features, pd.DataFrame)
            or not isinstance(calendar_features.index, pd.DatetimeIndex)
            or calendar_features.index.tz is None
            or len(calendar_features) != len(full_index)
            or not (calendar_features.index == full_index).all()
            or not len(calendar_features.columns)
        ):
            raise ValueError("Timestral calendar features must align with the full history and forecast grid")
        covariates = np.ascontiguousarray(_finite_values(calendar_features, "Calendar features").T[None, :, :])

    # Celery worker children load their own models. Serialize the first load if
    # several forecast tasks in the same process request the same checkpoint.
    with _MODEL_LOAD_LOCK:
        model = _load_model(Path(weights_dir).expanduser().resolve(), os.getpid())
    forecast = model.forecast(context=context, prediction_length=_HORIZON, known_covariates=covariates)
    values = forecast.quantiles.cpu().numpy().astype(float, copy=False)
    levels = np.asarray(forecast.quantile_levels)
    if (
        values.shape != (1, 1, _HORIZON, len(_QUANTILES))
        or levels.shape != (len(_QUANTILES),)
        or not np.allclose(levels, _QUANTILES, rtol=0, atol=1e-7)
    ):
        raise ValueError("Timestral returned an unexpected horizon or quantile layout")
    bounds = values[0, 0]
    if not np.isfinite(bounds).all() or (np.diff(bounds, axis=1) < -1e-5).any():
        raise ValueError("Timestral returned nonfinite or crossing quantiles")

    point = np.rint(bounds[:, _QUANTILES.index(0.5)])
    if current_occupancy is not None:
        point[0] = max(point[0], current_occupancy)
    bounds = np.maximum.accumulate(np.clip(bounds, 0, capacity), axis=1)

    result = pd.DataFrame(bounds, columns=[f"presence_q{level}" for level in _QUANTILES])
    result.insert(0, "presence", np.clip(point, 0, capacity))
    result.insert(0, "time", future_index)
    return result
