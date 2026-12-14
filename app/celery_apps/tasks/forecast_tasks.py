from celery.utils.log import get_task_logger

from app.celery_apps.task_names import GENERATE_PILOT_FORECAST
from app.celery_apps.worker import celery_app
from app.db.session import SessionLocal
from app.services.ev_forecast.celery_pipeline import (
    ForecastSuperseded,
    run_forecast_job,
)
from app.services.ev_forecast.forecast_manifest import get_job_by_id

logger = get_task_logger(__name__)


@celery_app.task(name=GENERATE_PILOT_FORECAST)
def generate_pilot_forecast(job_id: str) -> dict:
    job = get_job_by_id(job_id)
    if job is None:
        logger.warning("Unknown forecast job_id=%s", job_id)
        return {"status": "error", "reason": "unknown_job", "rows": 0}
    if not job.enabled:
        logger.info("Job %s disabled; skip", job_id)
        return {"status": "skipped", "reason": "disabled", "rows": 0}

    from app.services.ev_forecast.management import now
    from app.models import ForecastJobDB

    db = SessionLocal()
    result = {"status": "error"}
    try:
        result = run_forecast_job(db, job)
        logger.info("Forecast job %s: %s", job_id, result)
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
