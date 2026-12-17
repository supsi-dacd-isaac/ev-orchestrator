"""Administrative lifecycle of a pilot forecast, independent of charging control."""

import csv
from datetime import timedelta
from typing import Annotated
from uuid import UUID
from zoneinfo import ZoneInfoNotFoundError

import holidays
import pandas as pd
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.db.session import SessionLocal
from app.models import EvPilotForecastTimeseries as Point
from app.models import (
    ForecastHistorySnapshot,
    ForecastJobDB,
    ForecastOperation,
)
from app.services.common.auth import get_current_user
from app.services.common.authorization import ensure_pilot_access, require_admin
from app.services.ev_forecast import management as mg
from app.services.ev_forecast.celery_pipeline import (
    _pilot_capacity,
    charging_sessions_to_forecast_df,
)
from app.services.ev_forecast.evaluation import occupancy, series, session_energy
from app.services.ev_forecast.history import Discovery, bulk_history, describe_history
from app.services.ev_forecast.scheduling import next_issue_estimate, timing_options, validate_timing
from app.services.ev_forecast.site_calendar import SiteCalendar


def scope(pilot_id: UUID, user=Depends(get_current_user)):
    require_admin(user)
    with SessionLocal() as db:
        pilot = ensure_pilot_access(db, user, pilot_id)
        try:
            yield db, pilot
        except (ValueError, ZoneInfoNotFoundError, OverflowError, TypeError) as exc:
            raise HTTPException(422, str(exc)[:300]) from exc


router = APIRouter(
    prefix="/forecaster/pilot/{pilot_id}/management", tags=["forecast management"]
)


def job(db, pilot, lock=False):
    q = select(ForecastJobDB).filter_by(id_pilot=pilot.id)
    rows = db.scalars(q.with_for_update() if lock else q).all()
    if len(rows) != 1:
        raise HTTPException(409, "Management requires exactly one job for this pilot")
    return rows[0]


def operation(db, pilot, run_id):
    run = db.scalar(select(ForecastOperation).filter_by(id=run_id, id_pilot=pilot.id))
    if run is None:
        raise HTTPException(404, "Operation not found for this pilot")
    return run


@router.get("")
def overview(ctx=Depends(scope)):
    db, pilot = ctx
    row = job(db, pilot)
    ops = db.scalars(
        select(ForecastOperation)
        .filter_by(id_pilot=pilot.id)
        .where(ForecastOperation.kind.in_(("train", "backtest")))
        .order_by(ForecastOperation.created_at.desc())
        .limit(100)
    ).all()
    # A busy pilot can have many more backtests than candidates. Keep every
    # selectable version (and any interrupted deletion) accessible to operators.
    if len(ops) == 100:
        ops.extend(
            db.scalars(
                select(ForecastOperation)
                .filter_by(id_pilot=pilot.id, kind="train")
                .where(
                    ForecastOperation.status.in_(("ready", "deleting")),
                    ForecastOperation.id.not_in([r.id for r in ops]),
                )
                .order_by(ForecastOperation.created_at.desc())
            )
        )
    snaps = db.scalars(
        select(ForecastHistorySnapshot)
        .filter_by(id_pilot=pilot.id)
        .order_by(ForecastHistorySnapshot.created_at.desc())
        .limit(100)
    )
    issues = db.scalars(
        select(Point.run_at)
        .filter_by(id_pilot=pilot.id)
        .distinct()
        .order_by(Point.run_at.desc())
        .limit(96)
    )
    last = row.last_result or {}
    timing = timing_options(row.options)
    next_estimate = None
    if row.enabled:
        next_estimate = next_issue_estimate(
            row.predict_periodicity_minutes, mg.now(), last.get("at"), timing["issue_lead_minutes"]
        )
    summaries = []
    for r in ops:
        item = mg.serialize(r)
        item["summary"] = {
            k: v for k, v in r.summary.items() if k not in ("origins", "by_step")
        }
        summaries.append(item)
    return {
        **timing,
        "step_minutes": row.sim_dt_hours * 60 if row.kind == "sim" else pd.Timedelta(row.freq).total_seconds() / 60,
        "version_deletion": True,
        "active_version_id": row.active_version_id,
        "retrain_days": (row.options or {}).get("retrain_days") if row.next_retrain_at else None,
        "next_retrain_at": row.next_retrain_at,
        "predict_periodicity_minutes": row.predict_periodicity_minutes,
        "capacity": _pilot_capacity(db, pilot.id),
        "enabled": row.enabled,
        "model": row.kind,
        "options": row.options or {},
        "next_estimate": next_estimate,
        "last_result": last,
        "issues": list(issues),
        "operations": summaries,
        "snapshots": [
            dict(
                id=s.id,
                sessions=s.sessions,
                created_at=s.created_at,
                data_through=s.data_through,
            )
            for s in snaps
        ],
    }


@router.get("/history")
def history(ctx=Depends(scope)):
    return describe_history(*ctx)


class ImportFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    discovery: Discovery | None = None
    csv: str = Field(min_length=1, max_length=8388608)
    confirmation: str | None = None


@router.post("/history")
def import_file(payload: ImportFile, ctx=Depends(scope)):
    db, pilot = ctx
    job(db, pilot, lock=True)
    try:
        return bulk_history(
            db, pilot.id, payload.csv, payload.confirmation, payload.discovery
        )
    except csv.Error as exc:
        raise HTTPException(422, "Invalid CSV quoting or field size") from exc


class CalendarYear(BaseModel):
    country: str
    subdivision: str | None = None
    year: int = Field(ge=1900, le=2150)


@router.post("/holidays")
def holiday_preview(payload: CalendarYear, ctx=Depends(scope)):
    site = SiteCalendar(
        dict(country=payload.country, subdivision=payload.subdivision or None),
        ctx[1].timezone_name,
    )
    days = holidays.country_holidays(
        site.country, subdiv=site.subdivision, years=payload.year
    )
    return {d.isoformat(): name for d, name in days.items()}


@router.post("/train", status_code=202)
def queue_training(payload: mg.Training, ctx=Depends(scope)):
    db, pilot = ctx
    config = mg.training_config(db, job(db, pilot), payload)
    return mg.serialize(mg.enqueue(db, pilot.id, "train", config))


@router.post("/backtest", status_code=202)
def queue_validation(payload: mg.Validation, ctx=Depends(scope)):
    db, pilot = ctx
    # Serialize the ready check and enqueue with deletion of the same version.
    config = mg.validation_config(
        job(db, pilot, lock=True), operation(db, pilot, payload.version_id), payload
    )
    return mg.serialize(mg.enqueue(db, pilot.id, "backtest", config))


@router.delete("/versions/{version_id}")
def delete_version(version_id: UUID, ctx: Annotated[tuple, Depends(scope)]):
    """Permanently remove an inactive fit, keeping historical curves and tests."""
    db, pilot = ctx
    row = job(db, pilot, lock=True)
    target = operation(db, pilot, version_id)
    if target.kind != "train" or target.config.get("job_id") != row.job_id:
        raise HTTPException(404, "Version not found for this job")
    if row.active_version_id == version_id:
        raise HTTPException(
            409, "Activate another forecaster before deleting this one."
        )
    if target.status not in ("ready", "deleting"):
        raise HTTPException(409, "Only completed training versions can be deleted.")
    pending = db.scalar(
        select(ForecastOperation.id)
        .filter_by(id_pilot=pilot.id, kind="backtest")
        .where(
            ForecastOperation.status.in_(("queued", "running")),
            ForecastOperation.config["version_id"].as_string() == str(version_id),
        )
        .limit(1)
    )
    if pending:
        raise HTTPException(
            409, "Wait for the backtest to finish before deleting this forecaster."
        )
    try:
        mg.delete_version(db, target)
    except OSError as exc:
        mg.log.exception("Cannot remove forecaster %s", version_id)
        raise HTTPException(
            503,
            "Could not remove model files. Check shared storage and retry deletion.",
        ) from exc
    return {"deleted_version_id": version_id}


@router.get("/operations/{run_id}")
def get_operation(run_id: UUID, ctx=Depends(scope)):
    return mg.serialize(operation(*ctx, run_id))


@router.get("/operations/{run_id}/series/{index}")
def read_series(run_id: UUID, index: int, ctx=Depends(scope)):
    run = operation(*ctx, run_id)
    if (
        run.kind != "backtest"
        or run.status != "ready"
        or not 0 <= index < len(run.summary["origins"])
    ):
        raise HTTPException(404, "No such evaluation issue")
    return series(run, index)


class Published(BaseModel):
    run_at: mg.AwareDatetime


@router.post("/published")
def read_published(payload: Published, ctx=Depends(scope)):
    db, pilot = ctx
    points = db.scalars(
        select(Point)
        .filter_by(id_pilot=pilot.id, run_at=payload.run_at)
        .order_by(Point.forecast_time)
    ).all()
    if not points:
        raise HTTPException(404, "Issue not found")
    grid = pd.DatetimeIndex([p.forecast_time for p in points])
    now = mg.now()
    context = points[0].forecast_context or {}
    step = pd.Timedelta(minutes=context.get("interval_minutes", 15))
    sessions = charging_sessions_to_forecast_df(
        db, pilot.id, end_time_after=grid[0] - step, as_of=now, include_open=True
    )
    actual = occupancy(sessions, grid, step)
    estimates = session_energy(sessions, grid, step)
    labelled = context.get("interval_label") == "end"
    return [
        {
            "timestamp": p.forecast_time,
            "forecast": p.presence,
            "actual": float(a) if t <= now and labelled else None,
            "energy_kWh": p.energy_kwh,
            "estimated_energy_kWh": kwh if t <= now and labelled else None,
            "energy_quantiles": {
                k.removeprefix("energy_q"): v
                for k, v in (p.quantiles_json or {}).items()
                if k.startswith("energy_q")
            } or None,
            "low": (p.quantiles_json or {}).get("presence_q0.1"),
            "high": (p.quantiles_json or {}).get("presence_q0.9"),
            "context": p.forecast_context,
        }
        for p, a, t, kwh in zip(points, actual, grid, estimates)
    ]


class Schedule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool
    predict_periodicity_minutes: int = Field(ge=1, le=1440)
    issue_lead_minutes: int = Field(default=0, ge=0, le=1440)
    live_persistence_minutes: int = Field(default=15, ge=0, le=1440)
    retrain_days: int | None = Field(default=None, ge=1, le=365)


class Switch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version_id: UUID | None
    expected_active: UUID | None
    schedule: Schedule | None = None
    expected_schedule: Schedule | None = None


@router.post("/activate")
def activate(payload: Switch, ctx=Depends(scope)):
    """Promote a ready candidate or restore the original unmanaged job."""
    db, pilot = ctx
    row = job(db, pilot, lock=True)
    if row.active_version_id != payload.expected_active:
        raise HTTPException(409, "Active version changed. Reload before switching.")
    previous_days = (row.options or {}).get("retrain_days") if row.next_retrain_at else None
    timing = timing_options(row.options)
    previous = {
        **timing,
        "enabled": row.enabled,
        "predict_periodicity_minutes": row.predict_periodicity_minutes,
        "retrain_days": previous_days,
    }
    if payload.expected_schedule and any(
        previous[key] != value
        for key, value in payload.expected_schedule.model_dump(exclude_unset=True).items()
    ):
        raise HTTPException(409, "Schedule changed. Reload before switching.")
    switching = payload.version_id != row.active_version_id
    if payload.version_id:
        target = operation(db, pilot, payload.version_id)
        if (
            target.status != "ready"
            or target.kind != "train"
            or target.config["job_id"] != row.job_id
        ):
            raise HTTPException(
                409, "Only a ready version of this job can be activated"
            )
        settings = target.config["job"]
        if row.active_version_id is None:
            row.legacy_config = {k: getattr(row, k) for k in settings}
    elif not switching and payload.schedule:
        # An unversioned job can still be scheduled without restoring a model.
        settings = {}
    else:
        if not row.legacy_config:
            raise HTTPException(409, "No previous configuration")
        settings = row.legacy_config
        row.legacy_config = None
    watermark = (row.options or {}).get("live_valid_at")
    for key, value in settings.items():
        setattr(row, key, value)
    if watermark:
        row.options = {**(row.options or {}), "live_valid_at": watermark}
    if payload.schedule:
        row.enabled = payload.schedule.enabled
        row.predict_periodicity_minutes = payload.schedule.predict_periodicity_minutes
    # An omitted field preserves the timer on an existing version. An explicit
    # null disables it. Older clients may set the original recipe option.
    opts = dict(row.options or {})
    days = opts.pop("retrain_days", None) if switching else previous_days
    if payload.schedule and "retrain_days" in payload.schedule.model_fields_set:
        days = payload.schedule.retrain_days
    if days and (not payload.version_id or row.kind == "timestral"):
        raise HTTPException(422, "Automatic retraining requires a locally fitted version.")
    if days:
        opts["retrain_days"] = days
        if switching or days != previous_days:
            row.next_retrain_at = mg.now() + timedelta(days=days)
    else:
        opts.pop("retrain_days", None)
        row.next_retrain_at = None
    # Timing belongs to the pilot job, independently of the training recipe.
    for key in timing:
        if payload.schedule and key in payload.schedule.model_fields_set:
            timing[key] = getattr(payload.schedule, key)
        if timing[key] != timing_options(None)[key]:
            opts[key] = timing[key]
        else:
            opts.pop(key, None)
    if row.enabled:
        step = row.sim_dt_hours * 60 if row.kind == "sim" else pd.Timedelta(row.freq).total_seconds() / 60
        validate_timing(row.predict_periodicity_minutes, step, opts)
    if opts or row.options is not None:
        row.options = opts
    row.active_version_id = payload.version_id
    row.updated_at = mg.now()
    db.commit()
    return {
        "active_version_id": row.active_version_id,
        **timing,
        "retrain_days": days,
        "next_retrain_at": row.next_retrain_at,
        "enabled": row.enabled,
        "predict_periodicity_minutes": row.predict_periodicity_minutes,
        "model": row.kind,
    }
