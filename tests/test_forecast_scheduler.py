import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from redbeat.schedulers import RedBeatJSONDecoder, RedBeatJSONEncoder

from app.celery_apps.tasks import scheduled_tasks as tasks
from app.services.ev_forecast.scheduling import next_issue_estimate


@pytest.mark.parametrize("minutes", [1, 15, 60, 300, 1440])
def test_manifest_refresh_preserves_due_time(monkeypatch, minutes):
    entries = {}
    saves = []
    resets = []

    def lookup(key, app):
        return entries[key]

    def save(entry):
        saves.append(entry)
        # A round-trip through Redis represents the positional args as a list.
        entry.args = list(entry.args)
        entry.schedule = json.loads(
            json.dumps(entry.schedule, cls=RedBeatJSONEncoder), cls=RedBeatJSONDecoder
        )
        entries["redbeat:" + entry.name] = entry

    cls = tasks.RedBeatSchedulerEntry
    monkeypatch.setattr(cls, "from_key", staticmethod(lookup))
    monkeypatch.setattr(cls, "save", save)
    monkeypatch.setattr(cls, "reschedule", lambda entry, last_run_at: resets.append(entry))
    monkeypatch.setattr(cls, "delete", lambda entry: entries.pop("redbeat:" + entry.name))
    job = SimpleNamespace(id="example", enabled=True, predict_periodicity_minutes=minutes)
    for _ in range(16):
        tasks._sync_forecast_entry(job)
    assert len(saves) == 1
    if minutes == 300:
        assert saves[0].schedule.run_every == timedelta(hours=5)

    job.predict_periodicity_minutes = 30
    tasks._sync_forecast_entry(job)
    tasks._sync_forecast_entry(job)
    assert len(saves) == 2
    assert saves[-1].schedule.minute == {0, 30}
    assert resets == [saves[-1]]

    job.enabled = False
    tasks._sync_forecast_entry(job)
    tasks._sync_forecast_entry(job)
    assert not entries
    job.enabled = True
    tasks._sync_forecast_entry(job)
    assert len(saves) == 3


def _register(monkeypatch, minutes, current=None):
    saved = []
    resets = []
    cls = tasks.RedBeatSchedulerEntry
    monkeypatch.setattr(cls, "from_key", staticmethod(lambda key, app: current))
    monkeypatch.setattr(cls, "save", lambda entry: saved.append(entry))
    monkeypatch.setattr(cls, "reschedule", lambda entry, last_run_at: resets.append(last_run_at))
    job = SimpleNamespace(id="example", enabled=True, predict_periodicity_minutes=minutes)
    tasks._sync_forecast_entry(job)
    assert len(saved) == 1
    assert resets == ([saved[0].last_run_at] if current else [])
    return saved[0]


def test_migrate_legacy_timer_and_keep_quarters_after_delays(monkeypatch):
    now = datetime(2026, 12, 17, 14, 7, 23, tzinfo=timezone.utc)
    monkeypatch.setattr(tasks.scheduler_app, "now", lambda: now)
    old = tasks.RedBeatSchedulerEntry(
        name="ev_forecast_job_example",
        task=tasks.GENERATE_PILOT_FORECAST,
        args=("example",),
        schedule=tasks.interval_schedule(timedelta(minutes=15)),
        options={"queue": "celery"},
        app=tasks.scheduler_app,
        last_run_at=now - timedelta(minutes=12),
    )
    entry = _register(monkeypatch, 15, current=old)
    entry.schedule.nowfun = lambda: now
    assert entry.schedule.minute == {0, 15, 30, 45}
    assert entry.last_run_at == now
    for elapsed in (15, 30, 45, 60, 75):
        slot = datetime(2026, 12, 17, 14, tzinfo=timezone.utc) + timedelta(minutes=elapsed)
        assert next_issue_estimate(15, now, entry.last_run_at.isoformat()) == slot
        now = slot - timedelta(seconds=1)
        assert not entry.is_due().is_due
        now = slot
        assert entry.is_due().is_due
        now += timedelta(seconds=37)
        entry.last_run_at = now
        assert not entry.is_due().is_due


@pytest.mark.parametrize("minutes", [1, 2, 3, 4, 5, 6, 10, 12, 15, 20, 30, 60, 120, 360, 1440])
def test_clock_estimate_matches_first_slot_and_midnight(monkeypatch, minutes):
    now = datetime(2026, 12, 31, 23, 59, 27, tzinfo=timezone.utc)
    entry = _register(monkeypatch, minutes)
    entry.schedule.nowfun = lambda: now
    midnight = datetime(2027, 1, 1, tzinfo=timezone.utc)
    assert entry.schedule.remaining_estimate(now) == midnight - now
    assert next_issue_estimate(minutes, now, None) == midnight
    now = midnight
    assert next_issue_estimate(minutes, now, None) == now + timedelta(minutes=minutes)
    assert entry.schedule.remaining_estimate(now) == timedelta(minutes=minutes)


@pytest.mark.parametrize("minutes", [7, 45, 90, 300])
def test_custom_intervals_do_not_restart_at_hour_boundaries(monkeypatch, minutes):
    entry = _register(monkeypatch, minutes)
    now = datetime(2026, 12, 17, 14, 58, 32, tzinfo=timezone.utc)
    delta = timedelta(minutes=minutes)
    assert entry.schedule.run_every == delta
    assert next_issue_estimate(minutes, now, None) is None
    assert next_issue_estimate(minutes, now, now.isoformat()) == now + delta


@pytest.mark.parametrize("period,lead", [(15, 1), (15, 5), (15, 20), (30, 5), (60, 5), (120, 65), (1440, 10)])
def test_advanced_clock_round_trip(monkeypatch, period, lead):
    from app.services.ev_forecast.scheduling import scheduled_origin

    cls = tasks.RedBeatSchedulerEntry
    saved = []
    monkeypatch.setattr(cls, "from_key", staticmethod(lambda key, app: saved[-1] if saved else None))
    monkeypatch.setattr(cls, "save", lambda entry: saved.append(entry))
    job = SimpleNamespace(id="advance", enabled=True, predict_periodicity_minutes=period,
                          options={"issue_lead_minutes": lead})
    tasks._sync_forecast_entry(job)
    entry = saved[0]
    assert entry.kwargs == {"period": period, "lead": lead}
    entry.schedule = json.loads(json.dumps(entry.schedule, cls=RedBeatJSONEncoder), cls=RedBeatJSONDecoder)
    tasks._sync_forecast_entry(job)
    assert len(saved) == 1
    origin = datetime(2026, 10, 25, tzinfo=timezone.utc)
    for _ in range(5):
        due = origin - timedelta(minutes=lead)
        now = due - timedelta(seconds=17)
        entry.schedule.nowfun = lambda: now
        assert entry.schedule.remaining_estimate(now) == due - now
        assert next_issue_estimate(period, now, None, lead) == due
        assert scheduled_origin(period, due + timedelta(seconds=23), lead) == origin
        origin += timedelta(minutes=period)


def test_lead_validation_and_defaults():
    from app.services.ev_forecast.scheduling import validate_timing

    validate_timing(7, 15, {})
    validate_timing(15, 15, {"issue_lead_minutes": 5})
    validate_timing(60, 15, {"issue_lead_minutes": 20, "input_mode": "calendar_only"})
    validate_timing(15, 15, {"issue_lead_minutes": 20, "on_stale": "calendar_only"})
    for period, step, lead in [(7, 15, 1), (5, 15, 1), (15, 15, 16), (90, 15, 1)]:
        with pytest.raises(ValueError):
            validate_timing(period, step, {"issue_lead_minutes": lead})
