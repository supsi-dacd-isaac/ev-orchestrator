"""Versioned, pilot-scoped candidate fitting and out-of-sample evaluation."""

import logging
import shutil
from datetime import datetime, timedelta, timezone
from time import monotonic
from typing import Literal
from uuid import UUID, uuid4

import pandas as pd
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.models import ForecastJobDB, ForecastOperation

from . import celery_pipeline as pipeline
from .evaluation import evaluate
from .forecast_manifest import ForecastJob
from .input_modes import ForecastOptions, validate_options
from .snapshots import decode_snapshot, get_snapshot, make_snapshot

log = logging.getLogger(__name__)
QUEUE = "forecast_training"
TASK = "ev_forecast.process_operation"


def now():
    return datetime.now(timezone.utc)


class Recipe(BaseModel):
    """Only model settings. The client cannot choose artifact paths or task names."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    kind: Literal["sim", "reg", "reg_prob", "timestral"]
    timezone: str = "UTC"
    freq: Literal["15min", "30min", "1h", "2h"] = "15min"
    horizon: int = Field(96, ge=1, le=192)
    sim_power_kw: float = Field(11, gt=0, le=1000)
    cal_fraction: float = Field(0.2, gt=0, lt=1)
    lags: list[int] | None = Field(None, min_length=1, max_length=192)
    options: ForecastOptions = Field(default_factory=ForecastOptions)

    def settings(self):
        if self.lags and not all(1 <= lag <= 2880 for lag in self.lags):
            raise ValueError("Each lag must be between 1 and 2880 steps")
        settings = self.model_dump(mode="json", exclude_none=True)
        settings["options"] = self.options.model_dump(
            mode="json", exclude_unset=True, exclude_none=True
        )
        settings["options"]["input_mode"] = self.options.input_mode
        for name in ("live_valid_at", "issue_lead_minutes", "live_persistence_minutes"):
            settings["options"].pop(name, None)
        settings.setdefault("lags", None)
        settings.update(
            sim_dt_hours=pd.Timedelta(self.freq) / pd.Timedelta(hours=1),
            sim_steps=self.horizon,
        )
        opt = validate_options(
            self.kind, settings["options"], self.timezone, self.freq, self.horizon
        )
        if opt.retrain_days and self.kind == "timestral":
            raise ValueError("Timestral has no local model to retrain")
        return settings


class Training(BaseModel):
    model_config = ConfigDict(extra="forbid")
    job: Recipe
    start: AwareDatetime | None = None
    end: AwareDatetime | None = None
    label: str = Field("", max_length=100)


class Validation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version_id: UUID
    start: AwareDatetime
    end: AwareDatetime
    stride_minutes: int = Field(1440, ge=15, le=10080)


def version_job(run):
    return ForecastJob(
        id=run.config["job_id"],
        id_pilot=run.id_pilot,
        enabled=False,
        artifact_path=f"{run.id}.pkl",
        version_id=run.id,
        predict_periodicity_minutes=15,
        **run.config["job"],
    )


def delete_version(db, run):
    """Called with the pilot job locked, after checking active and pending uses."""
    # The API and workers must share this volume. Only UUIDs from the scoped
    # training row select the directory, never an operator-supplied path.
    version_id = run.id
    base = pipeline.forecast_artifacts_dir().resolve()
    folder = base / "versions" / str(run.id_pilot) / str(version_id)
    # A plain Timestral version has no local fit. Its checkpoint is shared.
    needs_fit = run.config["job"]["kind"] != "timestral" or run.summary.get("fallback")
    if needs_fit and not folder.parent.is_dir():
        raise OSError("Pilot model storage unavailable")

    # Commit the fence before touching files. A crash or partial filesystem
    # failure must never leave a selectable version with missing artifacts.
    if run.status != "deleting":
        run.status, run.updated_at = "deleting", now()
        db.commit()
    # Serialize retries even after releasing the job lock. Neither activation
    # nor a new backtest accepts a version marked for deletion.
    target = db.get(ForecastOperation, version_id, with_for_update=True)
    if target is None:
        return
    if folder.resolve() != folder:
        raise OSError("Unexpected link in version storage")
    if folder.exists():
        shutil.rmtree(folder)
    db.delete(target)
    db.commit()


def serialize(run):
    return dict(
        id=str(run.id),
        kind=run.kind,
        status=run.status,
        created_at=run.created_at,
        updated_at=run.updated_at,
        config=run.config,
        summary=run.summary,
    )


def training_config(db, row, payload):
    job = payload.job.settings()
    opts = payload.job.options
    cutoff = now()
    if opts.snapshot_id:
        snap = get_snapshot(db, row.id_pilot, opts.snapshot_id, cutoff)
        if opts.input_mode == "calendar_only":
            cutoff = snap.data_through
    end = payload.end or cutoff
    if end > cutoff or (payload.start and payload.start >= end):
        raise ValueError(
            "Select a training interval ending by the available data cutoff"
        )
    return dict(
        job_id=row.job_id,
        job=job,
        label=payload.label,
        end=end.isoformat(),
        start=payload.start.isoformat() if payload.start else None,
    )


def validation_config(row, version, payload):
    if (
        version.kind != "train"
        or version.status != "ready"
        or version.config["job_id"] != row.job_id
    ):
        raise ValueError("Choose a ready version for this job")
    if not payload.start < payload.end <= now():
        raise ValueError(
            "Use a completed interval with the first issue before the end."
        )
    job = version_job(version)
    step = pd.Timedelta(job.freq)
    stride = pd.Timedelta(minutes=payload.stride_minutes)
    count = (payload.end - payload.start - job.horizon * step) // stride + 1
    at = pd.Timestamp(payload.start).tz_convert("UTC")
    if at.floor(step) != at or stride % step:
        raise ValueError("Align the first issue and the stride to the forecast grid")
    if not 1 <= count <= 384 or count * job.horizon > 40000:
        raise ValueError(
            "Use 1–384 complete horizons with up to 40,000 points in total"
        )
    # Keep the cutoff with the evaluation, even if its training version is
    # deleted later. Only count origins that produce a complete forecast.
    cutoff = pd.Timestamp(version.config["end"]).tz_convert("UTC")
    before = sum(at + i * stride < cutoff for i in range(count))
    warning = None
    if before:
        if job.kind == "timestral":
            warning = (
                f"Forecasts before the preparation cutoff · {before} of {count}. "
                "Timestral uses only the history available at each issue."
            )
        else:
            warning = (
                f"Forecasts before the training cutoff · {before} of {count}. "
                "The model may have seen these observations or later data. "
                "Accuracy may look better than on unseen data."
            )
    return {
        "job_id": row.job_id,
        "job": version.config["job"],
        "training_cutoff": cutoff.isoformat(),
        "issues_before_cutoff": before,
        "warning": warning,
        **payload.model_dump(mode="json"),
    }


def enqueue(db, pilot, kind, config):
    from app.celery_apps.worker import celery_app

    run = ForecastOperation(
        id=uuid4(),
        id_pilot=pilot,
        kind=kind,
        status="queued",
        created_at=now(),
        updated_at=now(),
        config=config,
        summary={},
    )
    db.add(run)
    db.commit()
    inference = kind == "forecast"
    try:
        celery_app.send_task(
            "ev_forecast.on_demand" if inference else TASK,
            args=[str(run.id)],
            queue="celery" if inference else QUEUE,
            retry=False,
            expires=300 if inference else 3600,
        )
    except Exception:
        log.exception("Unable to queue operation %s", run.id)
        db.refresh(run, with_for_update=True)
        if run.status == "queued":
            run.status, run.summary = (
                "failed",
                {
                    "error": "inference_queue_unavailable"
                    if inference
                    else "Training queue unavailable"
                },
            )
            db.commit()
    return run


def _fit(db, run):
    # Only a scheduled refresh can request a new export. Freeze in the worker,
    # outside the scheduler lock. Never edit an active version or its snapshot.
    cfg = run.config["job"]
    opts = cfg["options"]
    if run.config.get("scheduled_from") and opts.get("snapshot_id"):
        cutoff = datetime.fromisoformat(run.config["end"])
        snapshot = make_snapshot(db, run.id_pilot, cutoff)
        options = {**opts, "snapshot_id": str(snapshot.id)}
        run.config = {**run.config, "job": {**cfg, "options": options}}
        db.commit()
    job = version_job(run)
    config = run.config
    options = ForecastOptions.model_validate(job.options)
    end = datetime.fromisoformat(config["end"])
    history = None
    if options.snapshot_id is not None:
        snapshot = get_snapshot(db, job.id_pilot, options.snapshot_id, now())
        history = decode_snapshot(snapshot)
    df = (
        history
        if options.input_mode == "calendar_only"
        else pipeline.charging_sessions_to_forecast_df(db, job.id_pilot, as_of=end)
    )
    df = df.loc[df.end_time_connection <= end]
    if config["start"]:
        df = df.loc[df.start_time >= datetime.fromisoformat(config["start"])]
    if df.empty:
        raise ValueError("No completed sessions in the requested training interval")
    info = {
        "sessions": len(df),
        "first": df.start_time.min().isoformat(),
        "last": df.end_time_connection.max().isoformat(),
        "stations": int(df.station_id.nunique()),
    }
    db.commit()
    if job.kind == "timestral":
        import os

        from .timestral_adapter import _load_model, get_timestral_weights_dir

        if end - df.start_time.min() < timedelta(weeks=options.history_weeks):
            raise ValueError(
                "Not enough site history for the selected Timestral context"
            )
        _load_model(get_timestral_weights_dir(options.timestral_size), os.getpid())
        info["prepared"] = f"Timestral {options.timestral_size}M CPU"
    else:
        pipeline._train_and_save_model(
            job, df.reset_index(drop=True), trained_through=end
        )
    if options.input_mode == "live" and options.on_stale == "calendar_only":
        backup = pipeline.calendar_job(
            job, options.fallback_kind or job.kind, options.snapshot_id
        )
        pipeline._train_and_save_model(
            backup, history, trained_through=snapshot.data_through
        )
        info["fallback"] = backup.kind
    return info, None


def execute(db, operation_id):
    run = db.get(ForecastOperation, operation_id, with_for_update=True)
    if run is None or run.kind not in ("train", "backtest") or run.status != "queued":
        return
    run.status, run.updated_at = "running", now()
    db.commit()
    start = monotonic()

    def progress(i, n):
        run.summary, run.updated_at = {"completed": i, "total": n}, now()
        db.commit()

    try:
        if run.kind == "train":
            summary, data = _fit(db, run)
        else:
            version = db.get(ForecastOperation, UUID(run.config["version_id"]))
            if (
                version is None
                or version.id_pilot != run.id_pilot
                or version.status != "ready"
            ):
                raise ValueError("Version no longer available")
            summary, data = evaluate(db, version_job(version), run.config, progress)
        run.status, run.summary, run.data = "ready", summary, data
    except Exception as exc:
        db.rollback()
        log.exception("Forecast operation %s failed", operation_id)
        run = db.get(ForecastOperation, operation_id)
        reason = str(exc)[:300] if isinstance(exc, ValueError) else type(exc).__name__
        if isinstance(exc, (FileNotFoundError, ImportError)):
            reason = (
                "Missing model weights, runtime or version. Check the training worker."
            )
        run.status, run.summary = "failed", {"error": reason}
    run.updated_at = now()
    run.summary = {**run.summary, "seconds": round(monotonic() - start, 3)}
    db.commit()


def schedule_training(db):
    """Refresh candidates only. Promotion remains an explicit operator action."""
    # Celery can expire pending tasks or lose a worker without a callback.
    for state, limit in (
        ("queued", timedelta(hours=1)),
        ("running", timedelta(days=1)),
    ):
        db.query(ForecastOperation).filter(
            ForecastOperation.status == state,
            ForecastOperation.updated_at < now() - limit,
        ).update(
            {
                "status": "failed",
                "updated_at": now(),
                "summary": {
                    "error": f"Operation timed out while {state}. Check the training worker."
                },
            },
            synchronize_session=False,
        )
    db.commit()
    # The two clocks are independent. Only lock due rows, then check again
    # so concurrent schedulers cannot both submit the same refresh.
    ids = db.scalars(
        select(ForecastJobDB.id).where(
            ForecastJobDB.active_version_id.is_not(None),
            ForecastJobDB.next_retrain_at <= now(),
        )
    ).all()
    for job_id in ids:
        row = db.get(ForecastJobDB, job_id, with_for_update=True, populate_existing=True)
        tick = now()
        if not row or not row.next_retrain_at or row.next_retrain_at > tick:
            db.commit()
            continue
        days = (row.options or {}).get("retrain_days")
        if not row.active_version_id or not days or row.kind == "timestral":
            db.commit()
            continue
        active = db.get(ForecastOperation, row.active_version_id)
        if not active or active.status != "ready" or active.id_pilot != row.id_pilot:
            db.commit()
            continue
        pending = db.scalar(
            select(ForecastOperation.id)
            .filter_by(id_pilot=row.id_pilot, kind="train")
            .where(ForecastOperation.status.in_(("queued", "running")))
            .limit(1)
        )
        if pending:
            db.commit()
            continue
        # Enqueue commits the next deadline and candidate together. Skip
        # missed ticks after downtime instead of producing a burst of fits.
        delta = timedelta(days=days)
        row.next_retrain_at += (1 + (tick - row.next_retrain_at) // delta) * delta
        cfg = {
            **active.config,
            "end": tick.isoformat(),
            "scheduled_from": str(active.id),
            "label": "Scheduled refresh · " + tick.strftime("%Y-%m-%d %H:%M UTC"),
        }
        enqueue(db, row.id_pilot, "train", cfg)
