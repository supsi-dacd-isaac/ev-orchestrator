from __future__ import annotations

import logging
import hashlib
import json
import os
import tempfile
from dataclasses import replace
import pickle
import sys
import types
from datetime import datetime, timezone, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import numpy as np
import pandas as pd
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.models import Chargers, ChargingSessions, EvPilotForecastTimeseries
from app.services.ev_forecast.forecast_manifest import ForecastJob, forecast_artifacts_dir
from . import first_interval
from .input_modes import ForecastOptions, validate_options, effective_mode, age_counts
from .site_calendar import SiteCalendar
from .scheduling import timing_options
from .snapshots import decode_snapshot, get_snapshot
from app.config import FORECAST_ARTIFACT_MAX_AGE_DAYS

logger = logging.getLogger(__name__)

_LEGACY_PICKLE_MODULE = "forecasters_and_artifacts.ev_forecaster"


def _floor_to_sim_step(ts: pd.Timestamp, sim_dt_hours: float) -> pd.Timestamp:
    """Floor *ts* to a grid with spacing ``sim_dt_hours`` (used as simulation / origin anchor)."""
    minutes = int(round(max(sim_dt_hours, 1e-9) * 60))
    if minutes <= 0:
        return ts
    if minutes % 60 == 0:
        return ts.floor(f"{minutes // 60}h")
    return ts.floor(f"{minutes}min")


def _to_utc(value: pd.Timestamp | datetime) -> datetime:
    """
    Normalise a pd.Timestamp or datetime to a UTC-aware Python datetime.
    Columns use TIMESTAMP WITH TIME ZONE; psycopg2 with timezone=True round-trips
    tz-aware datetimes correctly.
    """
    ts = pd.Timestamp(value)
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    else:
        ts = ts.tz_convert("UTC")
    return ts.to_pydatetime()


def _observed_counts_at(
    db: Session,
    pilot_id: UUID,
    at: pd.Timestamp,
) -> dict[str, int] | None:
    """Per-station count of sessions that started but had not yet ended at *at* (UTC-aware).

    Returns None when no active sessions exist (so ForecasterSim.predict keeps its
    empty-state default rather than receiving an all-zero dict).
    """
    at_utc = _to_utc(at)
    rows = (
        db.query(Chargers.id, func.count(ChargingSessions.id))
        .join(ChargingSessions, ChargingSessions.id_charger == Chargers.id)
        .filter(
            Chargers.id_pilot == pilot_id,
            ChargingSessions.start_time <= at_utc,
            or_(
                ChargingSessions.end_time.is_(None),
                ChargingSessions.end_time > at_utc,
            ),
        )
        .group_by(Chargers.id)
        .all()
    )
    if not rows:
        return None
    return {str(charger_id): int(count) for charger_id, count in rows}


def _register_legacy_forecaster_pickle_modules() -> None:
    """Allow unpickling models saved as ``forecasters_and_artifacts.ev_forecaster``."""
    if _LEGACY_PICKLE_MODULE in sys.modules:
        return
    from app.services.ev_forecast import ev_total_forecaster as ev_forecaster_mod

    pkg = types.ModuleType("forecasters_and_artifacts")
    sys.modules["forecasters_and_artifacts"] = pkg
    sys.modules[_LEGACY_PICKLE_MODULE] = ev_forecaster_mod


def _resolved_artifact_path(job: ForecastJob) -> Path:
    base = forecast_artifacts_dir().resolve()
    if job.version_id is not None:
        suffix = "calendar" if (job.options or {}).get("input_mode") == "calendar_only" else "live"
        return base / "versions" / str(job.id_pilot) / str(job.version_id) / f"{job.kind}-{suffix}.pkl"
    path = (base / job.artifact_path).resolve()
    if not path.is_relative_to(base) or path == base or path.is_relative_to(base / "versions"):
        raise ValueError("artifact_path escapes FORECASTERS_ARTIFACTS_DIR")
    return path


def _reg_ctor_kwargs(job: ForecastJob) -> dict:
    """Match YAML → ForecasterReg / ForecasterRegProb constructor (freq, horizon, lags)."""
    k: dict = {"freq": job.freq, "timezone": job.timezone}
    if job.horizon is not None:
        k["horizon"] = job.horizon
    if job.lags is not None:
        k["lags"] = job.lags
    o = ForecastOptions.model_validate(job.options or {})
    if o.regression is not None:
        k["lgb_params"] = o.regression.model_dump()
    k.update(input_mode=o.input_mode, calendar=SiteCalendar(o.calendar, job.timezone) if o.calendar else None,
             use_connection_ages=o.use_connection_ages, statistics_resolution_minutes=o.statistics_resolution_minutes)
    return k


def _load_pickle(path: Path):
    _register_legacy_forecaster_pickle_modules()
    with open(path, "rb") as f:
        return pickle.load(f)


def _artifact_key(job: ForecastJob) -> tuple:
    """A profile width change invalidates the fitted statistics, even for frozen snapshots."""
    version = 6  # Trailing-interval averages and kWh, labelled at the right edge.
    o = ForecastOptions.model_validate(job.options or {})
    inputs = (o.input_mode, str(o.snapshot_id) if o.input_mode == "calendar_only" else None,
              json.dumps(o.calendar, sort_keys=True), o.use_connection_ages)
    return (
        version, job.id_pilot, job.kind, job.timezone, job.freq, job.horizon,
        tuple(job.lags) if job.lags is not None else None, job.cal_fraction, o.statistics_resolution_minutes,
    ) + (inputs if (o.input_mode != "live" or o.use_connection_ages or o.calendar) else ()) + (
        (o.regression.model_dump_json(),) if o.regression else ()
    )


def _train_and_save_model(job: ForecastJob, df: pd.DataFrame, *, trained_through: datetime):
    """Fit a model from completed sessions and store it for the next forecast."""
    from app.services.ev_forecast.ev_total_forecaster import (
        ForecasterReg, ForecasterRegProb, ForecasterSim,
    )

    path = _resolved_artifact_path(job)
    path.parent.mkdir(parents=True, exist_ok=True)

    if job.kind == "sim":
        params = _reg_ctor_kwargs(job)
        model = ForecasterSim(df, timezone=job.timezone, calendar=params["calendar"],
                              statistics_resolution_minutes=params["statistics_resolution_minutes"])
    elif job.kind == "reg_prob":
        model = ForecasterRegProb(
            df,
            cal_fraction=job.cal_fraction,
            **_reg_ctor_kwargs(job),
        )
        model.train(df=df, verbose=-1)
    else:
        model = ForecasterReg(df, **_reg_ctor_kwargs(job))
        model.train(df=df, verbose=-1)

    model.artifact_key = _artifact_key(job)
    model.training_cutoff = trained_through
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            pickle.dump(model, f, protocol=pickle.HIGHEST_PROTOCOL)
            f.flush()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
    logger.info("Trained and saved forecast artifact %s (kind=%s)", path, job.kind)
    return model


def _ensure_model(
    db: Session,
    job: ForecastJob, snapshot=None, *, as_of: datetime,
) -> tuple[object | None, dict]:
    """
    Load pickle if present and readable; otherwise train from pilot sessions and save.
    Returns (model, extra) where extra may include artifact_trained: bool and error reason.
    """
    from app.services.ev_forecast.ev_total_forecaster import InsufficientHistoryError

    path = _resolved_artifact_path(job)
    extra: dict = {"artifact_trained": False}

    if path.is_file() and path.stat().st_size > 0:
        stale = (
            job.version_id is None and snapshot is None and FORECAST_ARTIFACT_MAX_AGE_DAYS > 0
            and (datetime.now(timezone.utc).timestamp() - path.stat().st_mtime) / 86400
            > FORECAST_ARTIFACT_MAX_AGE_DAYS
        )
        if stale:
            logger.info(
                "Artifact %s is older than %d day(s); will retrain.",
                path, FORECAST_ARTIFACT_MAX_AGE_DAYS,
            )
        else:
            try:
                model = _load_pickle(path)
                # Older artifacts have no explicit cutoff. Use file time as a
                # conservative lower bound on when they were available.
                cutoff = getattr(model, "training_cutoff", datetime.fromtimestamp(path.stat().st_mtime, timezone.utc))
                if getattr(model, "artifact_key", None) == _artifact_key(job) and cutoff <= as_of:
                    return model, extra
                logger.info("Incompatible forecast artifact %s, retraining", path)
            except (OSError, pickle.UnpicklingError, EOFError, AttributeError) as e:
                logger.warning("Failed to load %s (%s); will retrain if data allows", path, e)

    if job.version_id is not None:
        return None, {**extra, "error": "active_version_unavailable"}
    df = decode_snapshot(snapshot) if snapshot is not None else charging_sessions_to_forecast_df(db, job.id_pilot, as_of=as_of)
    if df.empty:
        return None, {**extra, "error": "no_completed_sessions"}
    try:
        model = _train_and_save_model(job, df, trained_through=snapshot.data_through if snapshot is not None else as_of)
    except InsufficientHistoryError:
        return None, {**extra, "error": "insufficient_history_for_training"}
    except Exception as e:
        logger.exception("Training failed for job kind=%s", job.kind)
        return None, {**extra, "error": f"train_failed:{e!s}"}

    return model, {**extra, "artifact_trained": True}


def charging_sessions_to_forecast_df(
    db: Session,
    pilot_id: UUID,
    *,
    end_time_after: datetime | None = None,
    as_of: datetime | None = None,
    include_open: bool = False,
) -> pd.DataFrame:
    """Read completed sessions for training or a point-in-time prediction window.

    An ongoing connection contributes presence from its known start, but its
    eventual duration, departure and total kWh must not enter the features.
    """
    at = as_of or datetime.now(timezone.utc)
    q = (
        db.query(ChargingSessions)
        .join(Chargers, ChargingSessions.id_charger == Chargers.id)
        .filter(Chargers.id_pilot == pilot_id, ChargingSessions.start_time <= at)
    )
    if not include_open:
        q = q.filter(ChargingSessions.end_time <= at)
    if end_time_after is not None:
        q = q.filter(or_(ChargingSessions.end_time > end_time_after, ChargingSessions.end_time.is_(None)))

    rows = []
    for session in q.all():
        end = session.end_time
        completed = end is not None and end <= at
        duration = session.duration if completed else None
        if completed and duration is None:
            duration = (end - session.start_time).total_seconds() / 3600.0
        rows.append((
            session.start_time, end if completed else None,
            float(session.energy_delivered_kwh or 0) if completed else 0.0,
            str(session.id_charger), duration,
        ))
    return pd.DataFrame(rows, columns=[
        "start_time", "end_time_connection", "energy (kWh)", "station_id", "duration_connection",
    ])


def _quantile_dict_from_row(row: pd.Series) -> dict | None:
    out = {}
    for k, v in row.items():
        if not isinstance(k, str):
            continue
        if k.startswith("presence_q") or k.startswith("energy_q"):
            if pd.notna(v):
                out[k] = float(v)
    return out or None


class ForecastExpired(Exception):
    """The first interval closed or a newer dispatch became due during inference."""


class ForecastSuperseded(Exception):
    """The operator switched models or disabled this job during inference."""


def _publish(db, job, points, capacity):
    if points:
        first_interval.combine(points[0], capacity)
    if job.manual is not None:
        # The on-demand worker checks the current job and commits the points
        # together with its operation result, even when the schedule is off.
        job.manual.points.extend(points)
        return
    if job.guard_active:
        from app.models import ForecastJobDB

        # Switches use the same row lock. A slow inference must never replace a
        # newer active version's forecast after the switch has committed.
        current = db.query(ForecastJobDB).populate_existing().filter_by(
            id_pilot=job.id_pilot, job_id=job.id, enabled=True,
            active_version_id=job.version_id,
        ).with_for_update().first()
        if (current is None or current.predict_periodicity_minutes != job.predict_periodicity_minutes
                or timing_options(current.options) != timing_options(job.options)):
            raise ForecastSuperseded(job.id)
    db.add_all(points)
    if job.scheduled_until is not None:
        # The model, the row lock and staging the points can each take time.
        # Leave the transaction uncommitted so the task can roll it back.
        from .management import now
        db.flush()
        if now() >= job.scheduled_until:
            raise ForecastExpired(job.id)
    db.commit()


def _persist_reg_like(
    db: Session,
    job: ForecastJob,
    pred: pd.DataFrame,
    *,
    use_pdf: bool,
    run_at: datetime,
    forecast_anchor: pd.Timestamp | datetime,
    context: dict,
    capacity: int,
) -> int:
    """
    ``forecast_anchor`` is the time index of the last formatted input row (as-of instant the
    forecast conditions on). Stored as ``origin_time``; ``run_at`` remains job execution time.
    """
    artifact = job.artifact_path
    count = 0
    anchor_dt = _to_utc(forecast_anchor)
    to_add: list[EvPilotForecastTimeseries] = []
    for _, row in pred.iterrows():
        ft = row["time"]
        if not isinstance(ft, pd.Timestamp):
            ft = pd.Timestamp(ft)
        ft_dt = _to_utc(ft)
        qjson = None
        if use_pdf:
            qjson = _quantile_dict_from_row(row)
        to_add.append(
            EvPilotForecastTimeseries(
                id=uuid4(),
                id_pilot=job.id_pilot,
                run_at=run_at,
                origin_time=anchor_dt,
                forecast_time=ft_dt,
                presence=float(row["presence"]),
                energy_kwh=float(row["energy_consumed"]) if "energy_consumed" in row else None,
                forecast_context=context,
                artifact_name=artifact,
                quantiles_json=qjson,
            )
        )
        count += 1
    _publish(db, job, to_add, capacity)
    return count


def _persist_sim(
    db: Session,
    job: ForecastJob,
    pred: pd.DataFrame,
    *,
    run_at: datetime,
    start_time: pd.Timestamp,
    context: dict,
    capacity: int,
) -> int:
    artifact = job.artifact_path
    to_add: list[EvPilotForecastTimeseries] = []
    for ts, row in pred.iterrows():
        ft = ts if isinstance(ts, pd.Timestamp) else pd.Timestamp(ts)
        to_add.append(
            EvPilotForecastTimeseries(
                id=uuid4(),
                id_pilot=job.id_pilot,
                run_at=run_at,
                origin_time=_to_utc(start_time),
                forecast_time=_to_utc(ft),
                presence=float(row["connected_evs"]),
                energy_kwh=float(row["energy_delivered_kwh"]),
                forecast_context=context,
                artifact_name=artifact,
                quantiles_json=None,
            )
        )
    _publish(db, job, to_add, capacity)
    return len(to_add)


def plug_count(value) -> int:
    """Legacy connector labels such as Type2 represent one charging place."""
    count = str(value).strip()
    return int(count) if count.isdecimal() else 1


def _pilot_capacity(db: Session, pilot_id: UUID) -> int:
    """Include registered chargers without recent sessions."""
    plugs = db.query(Chargers.plugs).filter(Chargers.id_pilot == pilot_id).all()
    return sum(plug_count(value) for (value,) in plugs)


def _apply_reg_post_processing(
    pred: pd.DataFrame, capacity: int,
) -> pd.DataFrame:
    """Bound published forecasts after calibration, without rounding quantiles."""
    if capacity < 0:
        raise ValueError("Pilot capacity cannot be negative")
    pred = pred.copy()
    for column in pred.columns:
        if column == "presence" or column.startswith("presence_q"):
            pred[column] = pred[column].clip(lower=0, upper=capacity)
        elif column == "energy_consumed" or column.startswith("energy_q"):
            pred[column] = pred[column].clip(lower=0)
    return pred


def calendar_job(job, kind, snapshot_id):
    mode = "calendar_only"
    if kind != job.kind:
        # A fallback must keep the primary model's output cadence and horizon.
        if kind == "sim":
            step = pd.Timedelta(job.freq)
            job = replace(job, sim_dt_hours=step / pd.Timedelta(hours=1),
                          sim_steps=job.horizon or int(pd.Timedelta(days=1) / step))
        elif job.kind == "sim":
            step = pd.Timedelta(hours=job.sim_dt_hours)
            job = replace(job, freq=f"{step.value}ns", horizon=job.sim_steps)
    path = Path(job.artifact_path)
    job = replace(job, kind=kind, options={**(job.options or {}), "input_mode": mode},
                  artifact_path=str(path.with_name(f"{path.stem}.{kind}.calendar.{snapshot_id}.pkl")))
    return job


def output_step(job: ForecastJob) -> pd.Timedelta:
    if job.kind == "sim":
        return pd.Timedelta(hours=job.sim_dt_hours)
    return pd.Timedelta(job.freq)


def current_origin(job: ForecastJob, at: datetime) -> datetime:
    grid = pd.Timestamp(at)
    if job.kind == "sim":
        return _floor_to_sim_step(grid, job.sim_dt_hours).to_pydatetime()
    return grid.floor(job.freq).to_pydatetime()


def run_forecast_job(db: Session, job: ForecastJob, *, issue_time: datetime | None = None,
                     scheduled_start: datetime | None = None, replay: bool = False, candidate=None) -> dict | pd.DataFrame:
    """Replay uses historical issue times and never writes to the published series."""
    from app.services.ev_forecast.ev_total_forecaster import (  # noqa: WPS433
        ForecasterReg,
        ForecasterRegProb,
        ForecasterSim,
    )

    run_at = issue_time or datetime.now(timezone.utc)
    if run_at.utcoffset() is None:
        raise ValueError("Forecast issue requires a timezone")
    run_at = run_at.astimezone(timezone.utc)
    options = validate_options(job.kind, job.options, job.timezone, job.freq, job.horizon)
    # Keep observed time separate from the first interval start. Only an
    # explicit historical on-demand request moves the observation cutoff.
    target = job.manual.first_target if job.manual else None
    origin = scheduled_start
    if target is not None:
        origin = target - output_step(job)
        if target <= run_at:
            run_at = origin
    if replay and not job.version_id:
        raise ValueError("Replay requires a pinned version")
    kind, mode, reason = ((job.kind, options.input_mode, "replay") if replay
                          else effective_mode(job.kind, options, run_at))
    if (origin is not None and origin > run_at + timedelta(minutes=options.live_persistence_minutes)
            and options.input_mode == "live"):
        if options.on_stale != "calendar_only":
            return {"status": "skipped", "reason": "future_live_data_unavailable", "rows": 0}
        kind, mode, reason = options.fallback_kind or job.kind, "calendar_only", "future_live_data_unavailable"
    if mode is None:
        return {"status": "skipped", "reason": reason, "rows": 0, "artifact_trained": False}
    calendar = SiteCalendar(options.calendar, job.timezone) if options.calendar else None
    if calendar and calendar.available_from and calendar.available_from > run_at:
        return {"status": "skipped", "reason": "calendar_not_yet_available", "rows": 0, "artifact_trained": False}
    if options.calendar and not calendar.version:
        calendar_version = hashlib.sha256(json.dumps(options.calendar, sort_keys=True).encode()).hexdigest()[:16]
    else:
        calendar_version = calendar.version if calendar else None
    if job.manual and reason == "scheduled":
        reason = "on_demand"
    context = {"model": kind, "requested_model": job.kind, "input_mode": mode, "reason": reason,
               "version_id": str(job.version_id) if job.version_id else None,
               "state_valid_at": options.live_valid_at.isoformat() if options.live_valid_at else None,
               "calendar_version": calendar_version, "snapshot_id": None, "history_through": None}
    context.update(interval_minutes=output_step(job).total_seconds() / 60, interval_label="end",
                   occupancy_aggregation="time_weighted_mean", energy_aggregation="sum_kWh" if kind != "timestral" else None)
    if job.manual:
        context.update(trigger="on_demand", request_id=str(job.manual.request_id))
        if target is not None:
            context["forecast_at"] = target.isoformat()
    if scheduled_start is not None:
        context.update(trigger="scheduled", issue_lead_minutes=options.issue_lead_minutes,
                       forecast_at=(origin + output_step(job)).isoformat())
    projection = None
    if origin is not None and origin > run_at and mode == "live":
        from .persistence import project_connections
        projection = project_connections(db, job.id_pilot, run_at, origin, options)
        context["persistence"] = projection.summary
    if mode == "live" and not replay:
        start = origin or current_origin(job, run_at)
        # With completeness checks enabled, newer individual events do not
        # establish that the entire site's observations are complete.
        cutoff = options.live_valid_at if options.max_live_age_minutes else run_at
        if start < cutoff <= run_at < start + output_step(job):
            context["first_interval"] = first_interval.observe(
                db, job.id_pilot, start, cutoff, energy=kind != "timestral",
            )
    snapshot = None
    if mode == "calendar_only" and not replay:
        try:
            snapshot = get_snapshot(db, job.id_pilot, options.snapshot_id, run_at)
        except ValueError:
            return {"status": "skipped", "reason": "history_snapshot_unavailable", "rows": 0, "artifact_trained": False}
        context.update(snapshot_id=str(snapshot.id), history_through=snapshot.data_through.isoformat(),
                       export_available_from=snapshot.created_at.isoformat())
        job = calendar_job(job, kind, snapshot.id)
    if kind == "timestral":
        return _run_timestral(db, job, options, calendar, run_at, context, replay=replay, origin=origin)
    context["statistics_resolution_minutes"] = options.statistics_resolution_minutes
    if replay:
        model, ensure_meta = candidate, {}
    else:
        model, ensure_meta = _ensure_model(db, job, snapshot=snapshot, as_of=run_at)
    if model is None:
        reason = ensure_meta.get("error", "unknown")
        return {
            "status": "skipped" if reason.startswith("no_") or "insufficient" in reason else "error",
            "reason": reason,
            "rows": 0,
            "artifact_trained": False,
        }

    out_base = {
        "artifact_trained": bool(ensure_meta.get("artifact_trained")),
    }

    if job.kind == "sim":
        if not isinstance(model, ForecasterSim):
            return {
                **out_base,
                "status": "error",
                "reason": "model_type_mismatch_expected_ForecasterSim",
                "rows": 0,
            }
        # Use current wall-clock time as simulation origin so observed_counts
        # reflects vehicles that are connected RIGHT NOW, not historical data.
        now = pd.Timestamp(run_at)
        start_time = pd.Timestamp(origin) if origin is not None else _floor_to_sim_step(now, job.sim_dt_hours)
        # Query active sessions at actual now, NOT at the floored start_time.
        # Sessions that connected after the floor boundary (e.g. at 13:07 when
        # floor is 13:00) would fail start_time <= floored_at and be missed,
        # causing observed_counts=None and a zero-occupancy forecast.
        live = mode == "live"
        counts = None
        ages = None
        if projection is not None:
            counts = {key: len(values) for key, values in projection.ages.items()}
            if options.use_connection_ages:
                ages = projection.ages
        elif live:
            counts = _observed_counts_at(db, job.id_pilot, now)
        if projection is None and live and options.use_connection_ages:
            sessions = (db.query(ChargingSessions.id_charger, ChargingSessions.start_time)
                        .join(Chargers, ChargingSessions.id_charger == Chargers.id)
                        .filter(Chargers.id_pilot == job.id_pilot, ChargingSessions.start_time <= now,
                                or_(ChargingSessions.end_time.is_(None), ChargingSessions.end_time > now)).all())
            ages = {}
            for station, start in sessions:
                ages.setdefault(str(station), []).append((now - start).total_seconds() / 3600)
            counts = {k: len(v) for k, v in ages.items()}
        if snapshot is not None or replay:
            seed_key = f"{job.id_pilot}/{options.snapshot_id}/{start_time.isoformat()}".encode()
            context["simulation_seed"] = int.from_bytes(hashlib.sha256(seed_key).digest()[:4], "big")
            model.rng = np.random.default_rng(context["simulation_seed"])
        pred = model.predict(
            steps=job.sim_steps,
            dt_hours=job.sim_dt_hours,
            power_kw=job.sim_power_kw,
            start_time=start_time,
            observed_counts=counts, observed_ages=ages, input_mode=mode, calendar=calendar,
            projected_energy=projection.energy if projection else None,
        )
        cap = options.capacity if options.capacity is not None else _pilot_capacity(db, job.id_pilot)
        pred["connected_evs"] = pred.connected_evs.clip(0, cap)
        if replay:
            return pd.DataFrame({
                "time": pred.index,
                "presence": pred.connected_evs.to_numpy(),
                "energy_consumed": pred.energy_delivered_kwh.to_numpy(),
            })
        n = _persist_sim(db, job, pred, run_at=run_at, start_time=start_time, context=context, capacity=cap)
        return {**out_base, "status": "ok", "rows": n}

    if not isinstance(model, (ForecasterReg, ForecasterRegProb)):
        return {
            **out_base,
            "status": "error",
            "reason": "model_type_mismatch_expected_ForecasterReg",
            "rows": 0,
        }

    # Use one clock reading for the lookback, calendar, live count and output
    # grid. Recent history may be entirely empty during a prolonged idle period.
    now = pd.Timestamp(run_at)
    anchor = pd.Timestamp(origin) if origin is not None else now.floor(model.freq)
    cutoff = anchor - (model.history_steps + 1) * model.delta
    if mode == "calendar_only":
        X, _, _, history = model.format(inference=True, as_of=anchor, with_history=True)
        current = None
    else:
        df = charging_sessions_to_forecast_df(
            db, job.id_pilot, end_time_after=_to_utc(cutoff), as_of=_to_utc(now), include_open=True,
        )
        X, _, _, history = model.format(df=df, inference=True, as_of=anchor, with_history=True)
        current = int(df.end_time_connection.isna().sum())
        X.loc[:, "presence_now"] = current
        if options.use_connection_ages:
            for name, values in age_counts(df.start_time, df.end_time_connection, pd.DatetimeIndex([anchor if projection else now])).items():
                X.loc[:, name] = values[0]
    probabilistic = job.kind == "reg_prob"
    if probabilistic and not isinstance(model, ForecasterRegProb):
        return {**out_base, "status": "error", "reason": "model_type_mismatch_expected_ForecasterRegProb", "rows": 0}
    pred = model.predict_pdf(X, history=history) if probabilistic else model.predict(X, history=history)
    capacity = options.capacity if options.capacity is not None else _pilot_capacity(db, job.id_pilot)
    if current is not None and current > capacity:
        logger.warning("Pilot %s has %d open sessions for %d places", job.id_pilot, current, capacity)
    pred = _apply_reg_post_processing(pred, capacity)
    if replay:
        return pred
    n = _persist_reg_like(
        db, job, pred, use_pdf=probabilistic, run_at=run_at, forecast_anchor=anchor, context=context, capacity=capacity,
    )
    return {**out_base, "status": "ok", "rows": n}


def _run_timestral(db, job, options, calendar, run_at, context, *, replay=False, origin=None):
    from .timestral_adapter import get_timestral_weights_dir, forecast_timestral
    anchor = pd.Timestamp(origin) if origin is not None else pd.Timestamp(run_at).floor("15min")
    index = pd.date_range(end=anchor, periods=options.history_weeks * 672, freq="15min").tz_convert(job.timezone)
    known_since = db.query(func.min(ChargingSessions.start_time)).join(
        Chargers, Chargers.id == ChargingSessions.id_charger,
    ).filter(Chargers.id_pilot == job.id_pilot).scalar()
    if known_since is None or known_since > index[0]:
        return {"status": "skipped", "reason": "insufficient_timestral_history", "artifact_trained": False, "rows": 0}
    df = charging_sessions_to_forecast_df(db, job.id_pilot, end_time_after=index[0] - pd.Timedelta(minutes=15), as_of=run_at, include_open=True)
    from .intervals import interval_values
    history = pd.Series(interval_values(df.start_time, df.end_time_connection, index, "15min"), index=index)
    future = pd.date_range(index[-1] + pd.Timedelta(minutes=15), periods=96, freq="15min")
    features = None
    if options.timestral_calendar:
        grid = index.append(future)
        site = (calendar or SiteCalendar(None, job.timezone)).features(grid)
        features = pd.DataFrame({"hour": grid.hour + grid.minute / 60, "weekday": grid.dayofweek,
                                 "weekend": (grid.dayofweek >= 5).astype(int),
                                 "public_holiday": site.public_holiday,
                                 "dst": np.array([bool(t.dst()) for t in grid], dtype=int)}, index=grid)
        if calendar and calendar.school_coverage:
            features["school_known"] = site.school_holiday.notna().astype(int)
            features["school_holiday"] = site.school_holiday.fillna(0)
        if calendar and (calendar.closed_dates or calendar.open_dates):
            features[["site_closed", "site_open"]] = site[["site_closed", "site_open"]]
    cap = options.capacity if options.capacity is not None else _pilot_capacity(db, job.id_pilot)
    pred = forecast_timestral(history, future, weights_dir=get_timestral_weights_dir(options.timestral_size),
                              calendar_features=features, capacity=cap)
    context.update(size_millions=options.timestral_size, history_weeks=options.history_weeks, history_through=min(index[-1], pd.Timestamp(run_at)).isoformat())
    if replay:
        return pred
    count = _persist_reg_like(db, job, pred, use_pdf=True, run_at=run_at, forecast_anchor=anchor, context=context, capacity=cap)
    return {"status": "ok", "rows": count, "artifact_trained": False}
