# Pilot presence forecasts

**Start with [live connections or calendar only](forecasters/integration.md)** to find the required messages, timing, privileges and complete API examples for each data source.

For versioned training, evaluation, activation and rollback, use the [forecasting handbook](forecasters/README.md). The direct job examples below apply to unmanaged jobs.

Use [on-demand generation](forecasters/api.md#generate-on-demand) for a single forecast or enable scheduled generation as well. Forecast generation and reads do not dispatch charging actions. A 15-minute job with 96 steps covers one day. Each timestamp ends the preceding interval. Occupancy is time-weighted mean connected vehicles. Energy is the total kWh delivered in that interval when available. See [interval semantics and the upgrade note](forecasters/README.md#interpreting-a-forecast-point).

## Select inputs and model

The cockpit's Forecast job tab and the authenticated `PATCH /forecaster/pilot/{pilot_id}/forecast_job` accept an explicit model choice. Existing jobs with no options keep their live input strategy. The `options` object is replaced as a whole on PATCH. To refresh only the feed watermark use the dedicated POST below.

| Model | Live | Calendar only | Outputs |
| --- | --- | --- | --- |
| sim | Actual connected counts. Optionally condition remaining time and energy on observed connection ages | Warm up a simulated site from the frozen history, including previous days | Simulated occupancy and energy |
| reg | Recent data and optional elapsed-time counts | Fit a dedicated regression on calendar and historical weekday/slot profile | Point occupancy and energy |
| reg_prob | Same point as reg. Calibrate on chronological held-out predictions | Fit and calibrate on calendar-only inputs | Point estimates and 11 quantiles |
| timestral | 2, 4, 8 or 12 weeks of observed occupancy, optionally with known calendar inputs | Unsupported. An explicit regression or simulation fallback can use a frozen export | Point occupancy and 21 quantiles. Energy is unavailable |

For a forecast-only site, populate the charging-session table through a trusted integration. An authorized administrator can create a session with `POST /db/sessions` and close it with `PUT /db/sessions/{session_id}`. Associate it with the registered charger, record the actual connection and disconnection timestamps with offsets, and retain the returned session ID. These routes do not invoke a charging policy. The existing `/events/vehicle_connected` and `/events/charging_update` routes compute charging actions. A site already using those routes can reuse the resulting sessions without writing them a second time. Do not use the control routes to implement a forecast-only integration. The feed watermark confirms receipt and does not create any session.

For age-aware jobs set `use_connection_ages` to true. Regressions count active sessions under one hour, from one to four hours and at least four hours. The simulator uses elapsed hours at each station. The numeric optional `capacity` overrides the sum of registered charging places. Set it to the simultaneous physical capacity, including points not recently used. All published presence quantiles are bounded by zero and this capacity.

### Example with live data

```json
{
  "kind": "timestral", "enabled": true, "freq": "15min", "horizon": 96,
  "timezone": "Europe/Brussels",
  "options": {
    "input_mode": "live", "timestral_size": 123, "history_weeks": 12,
    "timestral_calendar": true, "calendar": {"country": "BE", "version": "be-2026"}
  }
}
```

The job cadence is a separate setting (`predict_periodicity_minutes`) in the cockpit or the admin job API. The worker uses local time for features and UTC instants for comparisons and storage. Timestral waits for the configured lookback to be present. A site's first recorded session establishes the earliest known history for this adapter.

### Set the resolution of historical profiles

In the cockpit, open **Forecast job** and select **Statistics resolution (minutes)**.
The equivalent field is `options.statistics_resolution_minutes` on the pilot PATCH and admin job PUT.
Choose 15 (default), 30, 60 or 120. Omission preserves the 15-minute default. The next
run rebuilds the saved model when this value changes, including for frozen exports.
The occupancy response reports the effective value in `forecast_context.statistics_resolution_minutes`.

This example sets hourly profiles for a new live regression job that predicts 96 quarter-hours.
When editing an existing job, include the other options you want to retain.

```json
{
  "kind": "reg", "freq": "15min", "horizon": 96, "timezone": "Europe/Brussels",
  "options": {"input_mode": "live", "statistics_resolution_minutes": 60}
}
```

* **sim** groups local daily arrivals and duration/energy pairs by the selected width.
  After sampling a day per station it assigns each arrival once, uniformly within its
  slot. Capacity may limit admissions. For 24 hours at 15-minute steps, set
  `sim_steps=96` and `sim_dt_hours=0.25` in the cockpit or admin job API.
* **reg** and **reg_prob** keep the original target grid, recent lags and real-time
  state. Wider slots average past occupancy within each local slot before comparing
  previous days and weeks or computing weekday summaries. Incomplete wider slots at
  the forecast origin are excluded. Calendar-only models group the frozen observations
  by weekday and local slot. Finer settings cannot reconstruct missing measurements
  on a coarser output grid.
* The setting is independent of the emission schedule. Timestral only uses it for
  a fallback to a supported model. There is no automatic width selection.

For offline comparisons, pass `--statistics-resolution-minutes 60` to
`scripts.evaluate_ev_forecast_modes` and use a separate output directory for each run.

### Monthly export with no live events

1. Import completed sessions using the [two-step management CSV importer](forecasters/historical-data.md). The older multipart `POST /sessions/import_csv/{pilot_id}` accepts a different format with the header `start_time;end_time;end_charging_time;id_charger;energy_delivered_kwh` and day-first dates. Identify chargers by name. Import only the new records on each refresh.
2. After import, send `POST /forecaster/pilot/{pilot_id}/snapshots` with an aware cutoff, for example `{"data_through":"2026-11-01T00:00:00+01:00"}`. With `{}` the cutoff is now. The response includes the snapshot UUID, cutoff, creation time and session count. Creation never activates a job. Empty exports are rejected.
3. Select `calendar_only` and the returned UUID. The following example uses reg_prob. Replace the placeholder with the actual snapshot UUID.

```json
{
  "kind": "reg_prob", "enabled": true, "freq": "15min", "horizon": 96,
  "timezone": "Europe/Brussels",
  "options": {
    "input_mode": "calendar_only", "snapshot_id": "<snapshot UUID>",
    "calendar": {"country": "BE", "version": "be-2026"}
  }
}
```

The snapshot is an immutable copy of completed sessions, scoped to one pilot. Open sessions at the cutoff are excluded. The worker can reconstruct the same model after the live database changes. Each emission uses its issue time, local calendar and the selected frozen model or profiles. It does not query current connections or enforce an observed floor on the first point. When the next export arrives, create a new snapshot and explicitly select its UUID. A snapshot created today is not treated as available to a historical forecast yesterday. Without site history no generic scale is inferred.

### Unknown feed and fallback

See [generation lead and live persistence](forecasters/integration.md#generate-before-the-interval-starts) to set the timer, request a future first interval and inspect projected connections. Direct jobs use the same schedule endpoint with null version IDs.

A quiet site can have a known zero. A stopped feed cannot establish that. An operator or gateway can report that it has delivered a complete feed through a particular time via authenticated `POST /forecaster/pilot/{pilot_id}/forecast_feed` with `{"valid_at":"2026-11-04T08:00:00+01:00"}`, including during idle periods. Watermarks cannot move backwards or into the future.

- Set `max_live_age_minutes` to the maximum acceptable age. A missing, stale or future watermark yields a skipped emission by default. The public GET then still returns the previous run, with its original timestamp.
- To generate a fallback, set `on_stale` to `calendar_only` and supply a snapshot UUID. `fallback_kind` can be `reg`, `reg_prob` or `sim`; it is required for Timestral fallback. A fresh watermark restores the requested live model on the next emission.
- If no freshness threshold is set, live jobs retain the previous event-stream assumption. Explicit stale detection requires a completeness signal. No timeout can infer the state from the absence of plug events alone.

### Site calendar configuration

`country` and optional `subdivision` select the public holiday calendar in the Python holidays library. The school calendar is separate. Use local ISO dates for `school_periods` and `school_coverage`, each an array of inclusive `{"start":"YYYY-MM-DD","end":"YYYY-MM-DD"}` objects. Outside coverage the school status is unknown. Use `closed_dates` and `open_dates` for site exceptions. A school holiday can change the profile without closing the site. The simulator suppresses new arrivals on explicitly closed dates, while allowing vehicles already connected to depart. Regressions and Timestral use these dates as features. Supply `version` and an aware `available_from` for a dated calendar export.

Refresh school dates explicitly with the [OpenHolidays](https://www.openholidaysapi.org/en/) importer. The worker does not make external calendar requests. For the Flemish community, for example:

```sh
uv run --locked python -m scripts.import_ev_school_calendar --country BE --group BE-NL --start 2026-01-01 --end 2026-12-31 --version be-nl-2026
```

Select the actual community for the site and merge the returned snapshot into the calendar object. Brico HQ's community and substitute holidays require operator confirmation. Keep the export and its retrieval time when comparing predictions retrospectively.

## Read results

`GET /forecaster/pilot/{pilot_id}/total_occupancy` returns the latest run. Each point contains `timestamp`, `origin_time`, `occupancy`, a quantile map where available (e.g. keys `0.1`, `0.5`, `0.9`) and `forecast_context`. Context records the requested and effective model, mode, reason, calendar version, last reported feed watermark and historical export cutoff when applicable. For Timestral, `total_energy` returns null energy. Sim and reg return null quantiles. Old rows remain readable with null context. Reading a forecast never triggers training or policy execution.

## Enable the optional CPU runtime

The API upgrades a v0.2.3 database at startup. Follow the [upgrade and rollback guide](imp-upgrade.md) before replacing the running services. Snapshots contain site session history, so retain and protect them with the rest of the pilot database. Scheduled training of a frozen profile creates a fresh snapshot for its candidate. See [automatic retraining](forecasters/training.md#automatic-retraining).

- Install the optional pinned runtime with `uv sync --locked --extra timestral`, or build the service image with `--build-arg INSTALL_TIMESTRAL=true`.
- Run `python scripts/prepare_ev_timestral.py 123 --weights-dir /path/to/weights` and optionally repeat for 209. This operator step downloads and verifies the pinned model, configuration and licence. Mount that directory read-only into the worker and set `EV_TIMESTRAL_WEIGHTS_DIR` to its in-container path. No checkpoint is downloaded at startup or during inference.
- Size the worker concurrency and the CPU thread budget for the host, for example with OMP_NUM_THREADS and MKL_NUM_THREADS. The Elettra comparison used four physical cores per process and 96 steps. Serbia performance has not been measured.
- For a reproducible, forecast-only comparison on an approved session export, run `uv run python -m scripts.evaluate_ev_forecast_modes --help`. It uses a chronological training cutoff, evaluates time-weighted interval occupancy and can report separate weekday mornings, weekends, national holidays and the clock-change period.
