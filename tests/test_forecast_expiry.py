"""Exercise the real scheduled task with a controlled clock and disposable PostgreSQL."""

from datetime import datetime, timedelta, timezone

from test_forecast_input_modes import isolated_db as isolated_db
from test_live_persistence import seed

from app.celery_apps.tasks import forecast_tasks as tasks
from app.models import EvPilotForecastTimeseries as Point, ForecastJobDB
from app.services.ev_forecast import celery_pipeline as pipeline, management
from app.services.ev_forecast.forecast_manifest import job_from_row


def test_dispatch_expiry_and_slow_inference(isolated_db, monkeypatch, tmp_path):
    factory, _ = isolated_db
    midnight = datetime(2026, 12, 17, tzinfo=timezone.utc)
    previous = {"status": "ok", "rows": 96, "at": midnight.isoformat()}
    with factory() as db:
        _, _, row = seed(db, midnight)
        row.enabled = True
        db.commit()

    monkeypatch.setattr(tasks, "SessionLocal", factory)
    monkeypatch.setattr(pipeline, "forecast_artifacts_dir", lambda: tmp_path)
    task = tasks.generate_pilot_forecast

    def run(period, lead, start, finish, expected, dispatch=None):
        with factory() as db:
            row = db.query(ForecastJobDB).one()
            row.options = {"issue_lead_minutes": lead}
            row.predict_periodicity_minutes = period
            row.last_result = previous
            db.commit()
            job = job_from_row(row)
            before = db.query(Point).count()
        monkeypatch.setattr(tasks, "get_job_by_id", lambda _: job)
        times = iter([midnight + timedelta(minutes=start)])
        monkeypatch.setattr(management, "now", lambda: next(times, midnight + timedelta(minutes=finish)))
        sent = midnight + timedelta(minutes=-lead if dispatch is None else dispatch)
        task.push_request(headers={"forecast_dispatched_at": sent.isoformat()})
        try:
            result = task.run(job.id, lead=lead, period=period if lead else None)
        finally:
            task.pop_request()
        with factory() as db:
            if expected == "ok":
                assert result["status"] == "ok" and db.query(Point).count() == before + 96
                first = db.query(Point).filter_by(run_at=midnight + timedelta(minutes=start)).order_by(Point.forecast_time).first()
                assert first.origin_time == midnight
                assert first.forecast_time == midnight + timedelta(minutes=15)
                assert first.forecast_context["trigger"] == "scheduled"
            else:
                assert result == {"status": "skipped", "reason": expected, "rows": 0}
                assert db.query(Point).count() == before
                assert db.query(ForecastJobDB).one().last_result == previous

    # Even an hourly timer must discard the 00:15 point at or after 00:15.
    run(60, 5, 20, 20, "expired_slot")
    run(60, 5, 15, 15, "expired_slot")
    run(60, 0, 20, 20, "expired_slot")
    assert not list(tmp_path.glob("*.pkl"))  # rejected before model loading
    run(60, 5, 5, 6, "ok")
    run(60, 5, 14, 15, "expired_slot")  # elapsed while writing the curve
    run(15, 5, 9, 10, "expired_slot")   # next dispatch at 00:10
    run(15, 5, 10, 10, "expired_slot")
    run(15, 0, 4, 5, "ok")
    run(15, 0, 16, 16, "expired_slot")  # do not silently shift to the next origin
    run(7, 0, 11, 11, "expired_slot", dispatch=4)  # elapsed timers
