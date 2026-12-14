from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.celery_apps.tasks import scheduled_tasks as tasks


@pytest.mark.parametrize("minutes", [1, 15, 60, 300, 1440])
def test_manifest_refresh_preserves_due_time(monkeypatch, minutes):
    entries = {}
    saves = []

    def lookup(key, app):
        return entries[key]

    def save(entry):
        saves.append(entry)
        # A round-trip through Redis represents the positional args as a list.
        entry.args = list(entry.args)
        entries["redbeat:" + entry.name] = entry

    cls = tasks.RedBeatSchedulerEntry
    monkeypatch.setattr(cls, "from_key", staticmethod(lookup))
    monkeypatch.setattr(cls, "save", save)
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
    assert saves[-1].schedule.run_every == timedelta(minutes=30)

    job.enabled = False
    tasks._sync_forecast_entry(job)
    tasks._sync_forecast_entry(job)
    assert not entries
    job.enabled = True
    tasks._sync_forecast_entry(job)
    assert len(saves) == 3
