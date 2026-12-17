from datetime import timedelta

from celery.schedules import crontab, schedule as interval_schedule
from celery.utils.log import get_task_logger
from redbeat import RedBeatSchedulerEntry

from app.celery_apps.scheduler import scheduler_app
from app.celery_apps.task_names import GENERATE_PILOT_FORECAST
from app.config import FORECAST_PRUNE_ORPHAN_REDBEAT, REDBEAT_REDIS_URL
from app.services.ev_forecast.forecast_manifest import load_forecast_jobs
from app.services.ev_forecast.scheduling import clock_aligned, timing_options

logger = get_task_logger(__name__)


def _sync_forecast_entry(job) -> None:
    entry_name = f"ev_forecast_job_{job.id}"
    try:
        current = RedBeatSchedulerEntry.from_key(f"redbeat:{entry_name}", app=scheduler_app)
    except KeyError:
        current = None

    p = int(job.predict_periodicity_minutes)
    if not job.enabled or p <= 0:
        if current is not None:
            current.delete()
            logger.info("Removed RedBeat entry %s", entry_name)
        return

    lead = timing_options(getattr(job, "options", None))["issue_lead_minutes"]
    kwargs = {"lead": lead, "period": p} if lead else {}
    if lead:
        # Shift the whole clock grid backwards. The worker keeps the full
        # lead, even when it spans several intervals or crosses midnight.
        offset = -lead % p
        if p < 60:
            schedule = crontab(minute=list(range(offset, 60, p)))
        else:
            schedule = crontab(minute=offset % 60, hour=list(range(offset // 60, 24, p // 60)))
    elif clock_aligned(p):
        schedule = (
            crontab(minute=f"*/{p}")
            if p < 60
            else crontab(minute="0", hour=f"*/{p // 60}")
        )
    else:
        schedule = interval_schedule(run_every=timedelta(minutes=p))

    # Saving a newly constructed entry recomputes the Redis due score from
    # now. A minute-by-minute refresh would keep postponing interval jobs.
    options = {"queue": "celery"}
    if (
        current is not None
        and current.enabled
        and current.task == GENERATE_PILOT_FORECAST
        and current.schedule == schedule
        and tuple(current.args or ()) == (job.id,)
        and (current.kwargs or {}) == kwargs
        and current.options == options
    ):
        return

    entry = RedBeatSchedulerEntry(
        name=entry_name,
        task=GENERATE_PILOT_FORECAST,
        schedule=schedule,
        args=(job.id,),
        kwargs=kwargs,
        app=scheduler_app,
        options=options,
    )
    entry.save()
    if current is not None and current.schedule != schedule:
        # save() keeps the previous last_run_at via HSETNX. Reset it on a
        # cadence change, including migration from the old relative timer.
        # Otherwise RedBeat can dispatch early when it peeks at the next slot.
        entry.reschedule(last_run_at=entry.last_run_at)
    logger.debug("Synced RedBeat entry %s every %s min", entry_name, p)


@scheduler_app.task(queue="scheduler")
def check_and_schedule_tasks() -> None:
    jobs = load_forecast_jobs()
    active_ids = {j.id for j in jobs if j.enabled and j.predict_periodicity_minutes > 0}

    for job in jobs:
        _sync_forecast_entry(job)

    from app.db.session import SessionLocal
    from app.services.ev_forecast.management import schedule_training
    with SessionLocal() as db:
        schedule_training(db)
    if FORECAST_PRUNE_ORPHAN_REDBEAT:
        _prune_orphan_redbeat(active_ids)


def _prune_orphan_redbeat(active_ids: set[str]) -> None:
    import redis

    url = REDBEAT_REDIS_URL
    client = redis.StrictRedis.from_url(url)
    prefix = b"redbeat:ev_forecast_job_"
    for key in client.scan_iter(match="redbeat:ev_forecast_job_*"):
        if not key.startswith(prefix):
            continue
        jid = key.decode("utf-8").removeprefix("redbeat:ev_forecast_job_")
        if jid not in active_ids:
            client.delete(key)
            logger.info("Pruned orphan RedBeat key %s", key.decode("utf-8", errors="replace"))
