# Training and version control

A managed model belongs to one pilot and its job. New pilots have a disabled forecast job. Create any missing job through the administrative API before training. The cockpit and API use the same service.

First choose [live connections or calendar only](integration.md). A CSV can seed either mode. Select `live` only if session updates will continue. Select `calendar_only` and a snapshot for an operator that only delivers files. The training payload controls the data source. The [activation payload](#switch-schedule-and-roll-back) controls the timer.

## Example experiment

Use the [API setup](api.md) or [Python example](examples/candidate.py). This request trains a point regression using all completed sessions through the cutoff.

```json
{
  "label": "Live 30-minute profiles",
  "end": "2025-04-01T00:00:00+02:00",
  "job": {
    "kind": "reg",
    "freq": "15min",
    "horizon": 96,
    "timezone": "Europe/Brussels",
    "options": {
      "input_mode": "live",
      "statistics_resolution_minutes": 30,
      "use_connection_ages": true,
      "calendar": {"country": "BE"},
      "regression": {"n_estimators": 100, "num_leaves": 31, "learning_rate": 0.1}
    }
  }
}
```

Send this body to `POST management/train`. Keep the returned `id`. Poll the operation until it reaches `ready` or `failed`. Review the recorded first and last session timestamps, count, station count and duration. Training queues work even while the issue schedule is off. A ready fit has no effect on published forecasts until activation.

For a calendar-only candidate, replace the options with `{"input_mode":"calendar_only","snapshot_id":"<UUID>","statistics_resolution_minutes":60,"calendar":{"country":"BE"}}`. Use a snapshot whose data extends to the selected cutoff. Current connections, lags of live measurements and a watermark are unnecessary.

## Recipe reference

| Field | Values and effect |
| --- | --- |
| `start`, `end` | Optional aware timestamps outside `job`. Include sessions that start on or after start and finish by end. Defaults are all history through submission time or snapshot cutoff. Set end at or before the first issue to reserve unseen data. [Earlier backtests](validation.md#choosing-the-first-issue) run with a warning. |
| `job.kind` | `sim`, `reg`, `reg_prob` or `timestral` |
| `job.freq`, `job.horizon` | `15min`, `30min`, `1h`, `2h` and 1–192 steps. The defaults are 15 minutes and 96. Timestral requires these defaults. |
| `job.timezone` | IANA time zone, defaults to UTC. Set it explicitly for local behavior. |
| `job.sim_power_kw` | Positive per-vehicle charging power, default 11 kW, maximum 1000 |
| `job.lags` | Optional regression lags in output steps. Use 1–192 entries of 1–2880 steps. Omit for model defaults. |
| `job.cal_fraction` | Fraction reserved for reg_prob calibration, strictly between 0 and 1, default 0.2 |
| `options.input_mode`, `snapshot_id` | Live by default. A frozen primary or fallback needs a snapshot UUID. |
| `options.statistics_resolution_minutes` | 15 by default, also 30, 60 or 120. Affects local fitted profiles. Timestral uses this only for its optional fallback. |
| `options.capacity`, `use_connection_ages` | Optional nonnegative site ceiling. Use elapsed connections in live SIM and regression if enabled. |
| `options.regression` | 1–500 trees, 2–128 leaves, learning rate above 0 through 1. Defaults shown in the example. |
| `options.timestral_size`, `history_weeks`, `timestral_calendar` | 123 or 209 million parameters, 2/4/8/12 weeks, optional calendar features. Defaults 123, 12 and true. Preparation checks weights and history. Inference reads the rolling context. There is no site-specific fine-tuning. |
| `options.calendar` | [Calendar object](calendar.md) |
| `options.max_live_age_minutes`, `on_stale`, `fallback_kind` | Optional positive maximum age. Default response to stale inputs is `skip`. For `calendar_only` fallback also select a snapshot and a local model. Timestral requires an explicit fallback kind. |
| `options.retrain_days` | Legacy recipe default. Use `schedule.retrain_days` on activation to manage periodic training for live and calendar-only versions. |

## Automatic retraining

Use `POST management/activate` with both version IDs set to the active training ID from `GET management`. For example, a pilot with forecasts on demand only and retraining off can start weekly training without enabling automatic forecasts.

```json
{
  "expected_active": "00000000-0000-4000-8000-000000000001",
  "version_id": "00000000-0000-4000-8000-000000000001",
  "expected_schedule": {"enabled": false, "predict_periodicity_minutes": 15, "retrain_days": null},
  "schedule": {"enabled": false, "predict_periodicity_minutes": 15, "retrain_days": 7}
}
```

Replace both UUIDs and copy the three current fields from the overview into `expected_schedule`. Send an integer from 1 through 365 for `schedule.retrain_days`, or send `null` to stop future training. An omitted value keeps the existing training timer on the same version. On a version switch include the desired cadence explicitly. Without a choice the target recipe supplies the default. The server rejects a stale expectation with HTTP 409.

- Enabling, changing the number of days or activating another version starts the countdown. Read `next_retrain_at` in the overview. A day is 24 elapsed hours. Changing the forecast interval alone preserves this deadline.
- At the deadline the scheduler submits a **new candidate** to the training worker. Each run keeps the original training start and advances the end to submission time. If a training operation is in progress the scheduler waits. Missed deadlines produce one candidate on recovery. Disabling does not cancel work already submitted.
- Live models use completed sessions. For a frozen calendar model or fallback the worker creates a new immutable snapshot. Import new CSV data before the deadline. With no new sessions the fit can reuse the same history. The active snapshot stays unchanged.
- Inspect the operation labelled **Scheduled refresh** in Training. Backtest and activate explicitly. Automatic retraining supports `sim`, `reg` and `reg_prob`. Timestral uses pretrained weights. A failed refresh leaves the previous version in service.

## Switch, schedule and roll back

1. [Evaluate the fit](validation.md) and compare the intended version with alternatives. For production use, prepare a fresh candidate including recent data if the evaluation cutoff is old.
2. Read `active_version_id` from `GET management`. Send `POST management/activate` with the ready training UUID as `version_id` and the observed active UUID as `expected_active`. Use JSON `null` for the initial expected value. A concurrent change returns 409.
3. The model is available [on demand](api.md#generate-on-demand) as soon as activation succeeds. Omit `schedule` to retain the current timer. To activate and update it atomically, include both the desired `schedule` and the previously observed `expected_schedule`. Each contains `enabled` and `predict_periodicity_minutes` (integer, 1–1,440). A changed schedule returns HTTP 409 without modifying the model. To edit scheduling separately, enable with `PATCH forecast_job` and `{"enabled":true}` only when ready. Administrators can change `predict_periodicity_minutes` with `PUT /db/forecast_jobs/{job_id}`. Review the latest successful issue and actual input mode.
4. To roll back, repeat activation targeting a previous ready training UUID. Use `version_id: null` to restore the original unmanaged job. The forecast timer is preserved. Returning to an unmanaged job stops scheduled training.

Generic edits to versioned model settings are rejected. Reuse the recipe and train a new version. Legacy jobs without a promoted version retain their on-demand artifact behavior. A missing promoted artifact needs recovery from backup, a different version or a new fit. An inference does not silently retrain a promoted version.

Example of activating a first candidate with an automatic 15-minute interval. Replace the UUID and match the previous values to the management overview.

```json
{
  "version_id": "00000000-0000-4000-8000-000000000001",
  "expected_active": null,
  "expected_schedule": {"enabled": false, "predict_periodicity_minutes": 15},
  "schedule": {"enabled": true, "predict_periodicity_minutes": 15}
}
```

Set `schedule.enabled` to false for on-demand use alone. Activation does not trigger an immediate issue. Use an empty on-demand POST if you need a curve immediately. This leaves the timer unchanged.

### Automatic forecast times

The [illustrated timing guide](timing.md) compares dispatch, interval start and first point. It also shows how [live projection works before the interval](timing.md#live-at-2355) on APIs supporting a generation lead.

With zero lead, a **15-minute issue interval** schedules forecasts at **:00, :15, :30 and :45** every hour. The scheduler checks the registry once per minute. The first automatic issue is due at the next clock boundary **after registration**. For example, a job saved at 14:07 and registered at 14:08 is due at 14:15, then 14:30. Saving a change just before a boundary can miss that slot. Worker and queue delays can affect the actual publication time without shifting subsequent slots.

- Intervals shorter than an hour that divide 60 evenly use UTC minute boundaries. Whole-hour intervals that divide 24 hours evenly use UTC hour boundaries. Other intervals such as 7, 45 and 90 minutes keep an elapsed timer.
- Existing 15-minute schedules realign on the first registry refresh after upgrading. You do not need to re-enable them or retrain a model. The management API's `next_estimate` shows the next nominal clock boundary even before the first issue. It does not confirm publication.
- The issue interval, the time step of each predicted value and the retraining interval are independent. For a 15-minute output step and an issue at 14:15, the first point at 14:30 covers 14:15–14:30.

### When a scheduled forecast expires

The worker checks the dispatch time before starting and again before saving the results. A scheduled issue expires at the earlier of the **end of its first target interval** and the **next scheduled dispatch**. At that instant or later the worker skips it (`expired_slot`), preserving the previous forecast and its status. A queue delay never moves that issue to another interval.

For a first interval of 00:00–00:15 and a dispatch at 23:55, an hourly job expires at **00:15**. With a 15-minute issue period and the same five-minute lead, the next dispatch at **00:10** supersedes it first. At 00:05 both jobs are still eligible. A live model can [combine measurements and estimates](timing.md#live-at-0005) for the interval in progress. The dispatch deadline applies only to scheduled jobs.

### Generation lead and live persistence

The schedule belongs to the pilot. Change it at activation or in **Overview** without retraining. Both settings accept whole minutes from 0 through 1,440. Existing schedules default to zero lead and 15 minutes of live persistence.

- `schedule.issue_lead_minutes` advances the scheduled dispatch relative to the first interval start. For a 15-minute issue interval, a lead of 5 moves dispatches to **:10, :25, :40 and :55**. The output grid stays fixed. `next_estimate` refers to dispatch. Queue delays can reduce the available lead.
- A positive lead requires a clock-aligned issue interval that is a multiple of the output step. With a live model, choose a lead within the persistence limit or configure a calendar fallback. Calendar-only jobs need no projection.
- `schedule.live_persistence_minutes` limits how far to carry observations into the future for both scheduled and on-demand curves. Set it to 0 to require a fallback for any future start. It remains effective when the timer is off. The separate `max_live_age_minutes` controls whether the incoming feed is fresh enough to use.

See the [timing examples and API request](integration.md#generate-before-the-interval-starts).
