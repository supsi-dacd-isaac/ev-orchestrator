"""Issue a pilot forecast through the inference queue, independent of its timer."""

import gzip
import hashlib
import json
import logging
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta

import pandas as pd
from sqlalchemy import select

from app.models import ForecastJobDB, ForecastOperation

from . import celery_pipeline as pipeline
from .forecast_manifest import ManualIssue, job_from_row
from .management import enqueue, now
from .scheduling import timing_options

log = logging.getLogger(__name__)
TIMEOUT = timedelta(minutes=5)
PENDING = ("queued", "running")
UNSET = object()


def _identity(row):
    """A new model or a changed legacy recipe invalidates a queued issue."""
    values = asdict(job_from_row(row))
    for key in ("enabled", "predict_periodicity_minutes", "scheduled_until"):
        values.pop(key)
    if values["options"]:
        values["options"].pop("live_valid_at", None)
        values["options"].pop("retrain_days", None)
        values["options"].pop("issue_lead_minutes", None)
    values["options"] = values["options"] or {}
    digest = hashlib.sha256(json.dumps(values, default=str, sort_keys=True).encode())
    return {"job_id": str(row.id), "recipe": digest.hexdigest()}


def expire(db, pilot_id):
    db.query(ForecastOperation).filter(
        ForecastOperation.id_pilot == pilot_id,
        ForecastOperation.kind == "forecast",
        ForecastOperation.status.in_(PENDING),
        ForecastOperation.created_at < now() - TIMEOUT,
    ).update(
        {
            "status": "failed",
            "updated_at": now(),
            "summary": {"error": "inference_timeout"},
        },
        synchronize_session=False,
    )


class InvalidTarget(ValueError):
    pass


def request_issue(db, pilot_id, expected_active=UNSET, forecast_at=None):
    """Serialize requests per job and share an identical in-flight calculation."""
    rows = db.scalars(
        select(ForecastJobDB).filter_by(id_pilot=pilot_id).with_for_update()
    ).all()
    if len(rows) != 1:
        raise ValueError("This pilot needs exactly one forecast job")
    row = rows[0]
    if expected_active is not UNSET and row.active_version_id != expected_active:
        raise ValueError("Active model changed. Reload this pilot before generating.")
    config = _identity(row)
    if forecast_at is not None:
        job = job_from_row(row)
        step = pipeline.output_step(job)
        try:
            first = forecast_at.astimezone(UTC)
            if first.microsecond or pd.Timestamp(first).value % step.value:
                raise InvalidTarget(f"Align forecast_at to the job grid ({step})")
            origin = first - step
            options = job.options or {}
            if (
                origin > now() + timedelta(minutes=timing_options(options)["live_persistence_minutes"])
                and options.get("input_mode", "live") == "live"
                and options.get("on_stale") != "calendar_only"
            ):
                raise ValueError("future_live_data_unavailable")
            if first <= now() and not job.version_id:
                raise ValueError("Historical starts require an activated version")
            config["forecast_at"] = first.isoformat()
        except OverflowError as exc:
            raise InvalidTarget(
                "forecast_at is outside the supported date range"
            ) from exc
    expire(db, pilot_id)
    current = db.scalars(
        select(ForecastOperation)
        .filter_by(id_pilot=pilot_id, kind="forecast")
        .where(ForecastOperation.status.in_(PENDING))
    ).all()
    for request in current:
        if request.config == config:
            return request.id
    if current:
        raise ValueError("Another forecast is running for this pilot. Retry shortly.")
    return enqueue(db, pilot_id, "forecast", config).id


def process(db, request_id):
    """Never hold the job lock during inference or publish a superseded result."""
    run = db.get(ForecastOperation, request_id, with_for_update=True)
    if not run or run.kind != "forecast" or run.status != "queued":
        return
    pilot_id, identity = run.id_pilot, dict(run.config)
    at = identity.pop("forecast_at", None)
    manual = ManualIssue(request_id, datetime.fromisoformat(at) if at else None)
    run.status, run.updated_at = "running", now()
    db.commit()

    def current_job(lock=False):
        q = select(ForecastJobDB).filter_by(id_pilot=pilot_id)
        if lock:
            q = q.with_for_update().execution_options(populate_existing=True)
        rows = db.scalars(q).all()
        if len(rows) != 1 or _identity(rows[0]) != identity:
            raise pipeline.ForecastSuperseded(request_id)
        return replace(job_from_row(rows[0]), manual=manual)

    error = "inference_failed"
    try:
        job = current_job()
        issued = now()
        if issued - run.created_at >= TIMEOUT:
            error = "inference_timeout"
        else:
            result = pipeline.run_forecast_job(db, job, issue_time=issued)
            if result["status"] == "ok" and result["rows"] > 0:
                # The pipeline has staged its points. Publish them and the exact
                # run timestamp together, after checking for switches and expiry.
                with db.no_autoflush:
                    current_job(lock=True)
                    db.refresh(run, with_for_update=True)
                if run.status == "running" and now() - run.created_at < TIMEOUT:
                    if len(manual.points) != result["rows"]:
                        raise ValueError("Incomplete forecast")
                    if manual.first_target:
                        if manual.points[0].forecast_time != manual.first_target:
                            raise ValueError("The first forecast time is misaligned")
                        # Keep requests for a specific time separate from the live feed.
                        run.data = encode_curve(manual.points)
                    else:
                        db.add_all(manual.points)
                    run.status, run.updated_at = "ready", now()
                    run.summary = {"run_at": issued.isoformat(), "rows": result["rows"]}
                    db.commit()
                    return
                error = "inference_timeout"
            else:
                error = result.get("reason", error).split(":", 1)[0]
    except pipeline.ForecastSuperseded:
        error = "job_changed"
    except (FileNotFoundError, ImportError):
        log.exception("Inference runtime unavailable for request %s", request_id)
        error = "inference_runtime_unavailable"
    except Exception:
        log.exception("On-demand forecast %s failed", request_id)
    db.rollback()
    db.query(ForecastOperation).filter_by(id=request_id, status="running").update(
        {"status": "failed", "updated_at": now(), "summary": {"error": error}},
        synchronize_session=False,
    )
    db.commit()


def encode_curve(points):
    payload = {
        "context": points[0].forecast_context,
        "origin": points[0].origin_time.isoformat(),
        "rows": [
            [p.forecast_time.isoformat(), p.presence, p.energy_kwh, p.quantiles_json]
            for p in points
        ],
    }
    return gzip.compress(json.dumps(payload, allow_nan=False).encode())


def decode_curve(payload):
    from app.models import EvPilotForecastTimeseries as Point

    saved = json.loads(gzip.decompress(payload))
    return [
        Point(
            forecast_time=datetime.fromisoformat(stamp),
            presence=presence,
            energy_kwh=energy,
            quantiles_json=quantiles,
            origin_time=datetime.fromisoformat(saved["origin"]),
            forecast_context=saved["context"],
        )
        for stamp, presence, energy, quantiles in saved["rows"]
    ]
