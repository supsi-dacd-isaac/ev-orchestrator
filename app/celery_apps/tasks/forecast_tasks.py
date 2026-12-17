from dataclasses import replace
from datetime import datetime, timezone

from celery.utils.log import get_task_logger

from app.celery_apps.task_names import GENERATE_PILOT_FORECAST
from app.celery_apps.worker import celery_app
from app.db.session import SessionLocal
from app.services.ev_forecast.celery_pipeline import (
    ForecastExpired,
    ForecastSuperseded,
    current_origin,
    output_step,
    run_forecast_job,
)
from app.services.ev_forecast.forecast_manifest import get_job_by_id
from app.services.ev_forecast.scheduling import next_issue_estimate, scheduled_origin, timing_options

logger = get_task_logger(__name__)


@celery_app.task(name=GENERATE_PILOT_FORECAST, bind=True)
def generate_pilot_forecast(self, job_id: str, lead: int = 0, period: int | None = None) -> dict:
    job = get_job_by_id(job_id)
    if job is None:
        logger.warning("Unknown forecast job_id=%s", job_id)
        return {"status": "error", "reason": "unknown_job", "rows": 0}
    if not job.enabled:
        logger.info("Job %s disabled; skip", job_id)
        return {"status": "skipped", "reason": "disabled", "rows": 0}

    from app.services.ev_forecast.management import now
    from app.models import ForecastJobDB

    if (timing_options(job.options)["issue_lead_minutes"] != lead
            or (lead and period != job.predict_periodicity_minutes)):
        return {"status": "skipped", "reason": "job_changed", "rows": 0}
    stamp = (self.request.headers or {}).get("forecast_dispatched_at")
    sent = datetime.fromisoformat(stamp).astimezone(timezone.utc) if stamp else now()
    period = job.predict_periodicity_minutes
    origin = scheduled_origin(period, sent, lead) if lead else current_origin(job, sent)
    # The issue period can be longer OR shorter than the first target step.
    # Keep the dispatch grid even if a worker receives this job much later.
    next_dispatch = next_issue_estimate(period, sent, sent.isoformat(), lead)
    if next_dispatch is None:
        return {"status": "skipped", "reason": "invalid_period", "rows": 0}
    deadline = min(origin + output_step(job), next_dispatch)
    started = now()
    if started >= deadline:
        return {"status": "skipped", "reason": "expired_slot", "rows": 0}
    job = replace(job, scheduled_until=deadline)

    db = SessionLocal()
    result = {"status": "error"}
    try:
        result = run_forecast_job(db, job, issue_time=started, scheduled_start=origin)
        logger.info("Forecast job %s: %s", job_id, result)
        return result
    except ForecastExpired:
        db.rollback()
        result = {"status": "skipped", "reason": "expired_slot", "rows": 0}
        return result
    except ForecastSuperseded:
        db.rollback()
        result = {"status": "skipped", "reason": "job_changed", "rows": 0}
        return result
    except Exception:
        logger.exception("Forecast job %s failed", job_id)
        db.rollback()
        raise
    finally:
        try:
            # An obsolete job must not replace a newer slot's status either.
            if result.get("reason") not in {"expired_slot", "job_changed"}:
                db.query(ForecastJobDB).filter_by(
                    job_id=job.id, active_version_id=job.version_id
                ).update(
                    {
                        "last_result": {
                            "at": now().isoformat(),
                            "status": result["status"],
                            "reason": str(result.get("reason", ""))[:200],
                            "rows": result.get("rows", 0),
                        }
                    }
                )
                db.commit()
        finally:
            db.close()


@celery_app.task(name="ev_forecast.process_operation", ignore_result=True)
def process_operation(operation_id: str):
    from uuid import UUID
    from app.services.ev_forecast.management import execute

    with SessionLocal() as db:
        execute(db, UUID(operation_id))


@celery_app.task(name="ev_forecast.on_demand", ignore_result=True)
def issue_on_demand(request_id: str):
    from uuid import UUID
    from app.services.ev_forecast.on_demand import process

    with SessionLocal() as db:
        process(db, UUID(request_id))
