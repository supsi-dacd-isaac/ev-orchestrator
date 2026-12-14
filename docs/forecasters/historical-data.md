# Data contract and cadence

See the [integration guide](integration.md) for executable examples of the two workflows. It includes [which message to send at each time](integration.md#confirm-feed-completeness), the [calendar-only alternative](integration.md#calendar-only) and the [fallback rules](integration.md#when-live-data-are-missing).

Forecast occupancy is the [time-weighted mean over the preceding interval](README.md#interpreting-a-forecast-point). The instantaneous live input at time t counts sessions with `start_time <= t < end_time`. A vehicle that has finished charging but remains plugged in still counts. A live open session has no disconnection time. Historical fits use completed sessions and final energy. Supply one row per connection, including zero-energy visits. Never substitute charge duration for connection duration.

Register each charger in the correct pilot. Set `plugs` to its simultaneous vehicle capacity. A non-numeric legacy connector label counts as one. Where registration cannot represent the site limit, supply `options.capacity`. Inspect occupancy above capacity, repeated starts, unusually long connections, missing days and time-zone offsets before training. A blank part of the log can look like an empty site.

## Continuous updates

For a forecast-only integration, an administrator can create each connection with `POST /db/sessions`. The zeroes in this example initialize the separate per-session forecast fields. Replace the charger UUID.

```json
{
  "id_charger": "00000000-0000-4000-8000-000000000001",
  "start_time": "2025-03-03T08:10:00+01:00",
  "energy_delivered_kwh": 0,
  "forecasted_energy_kwh": 0, "forecasted_energy_kwh_std": 0,
  "forecasted_duration_hours": 0, "forecasted_duration_hours_std": 0,
  "controlled_charging_points": 0, "active": true
}
```

Save the returned session ID. At disconnection send `PUT /db/sessions/{session_id}` with actual times, hours and kWh.

```json
{
  "end_time": "2025-03-03T12:10:00+01:00",
  "end_charging_time": "2025-03-03T10:00:00+01:00",
  "energy_delivered_kwh": 12.6, "duration": 4, "active": false
}
```

Send changes as they happen or synchronize them before each issue. A site already using the control event routes can reuse the resulting sessions. Calling `/events/vehicle_connected` or `/events/charging_update` invokes policy logic. Avoid those routes for a forecast-only site.

If freshness checking is configured, also POST `{"valid_at":"2025-03-03T12:15:00+01:00"}` to `/forecaster/pilot/{pilot_id}/forecast_feed` once the feed is complete through that time. Advance it even when no events occurred. For example, report every 15 minutes and use `max_live_age_minutes: 30` to tolerate one missed update. The timestamp must be timezone-aware, monotonic and no later than now. A watermark never inserts a session. A missing or expired watermark triggers the configured skip or calendar fallback. Without a maximum age there is no freshness check.

## Periodic file

For a new pilot use **Forecast job → Guided setup** or the [discovery API](api.md#register-chargers-from-a-file). With existing registrations you can also use the standard **History** import. Submit UTF-8 CSV as the JSON field `csv`. Use semicolons, a decimal point or comma for kWh, stable charger **names** in `id_charger` and ISO 8601 times with explicit offsets.

```csv
id_charger;start_time;end_time;energy_delivered_kwh;end_charging_time
EV1;2025-03-03T08:10:00+01:00;2025-03-03T12:10:00+01:00;12.6;2025-03-03T10:00:00+01:00
EV1;2025-03-04T09:00:00+01:00;2025-03-04T11:00:00+01:00;0;
```

The final column is optional. Use at most 50,000 data rows and 8 MiB per file. Preview first. Send the same CSV again with `confirmation` equal to its returned `digest`. Errors block the entire batch. The API reports the first 15 problems. The standard import rejects ambiguous or unknown chargers, negative or non-finite energy, invalid dates, future disconnections and conflicting sessions. Charger and connection start identify a duplicate. Matching end and energy are skipped. No existing session is overwritten.

### Check the proposed registrations

Guided setup matches names within the selected pilot and lets you map file identifiers to existing chargers or register new ones. Review the mapping on every upload. Two identifiers cannot share a destination. Changes require a fresh preview. Existing charger settings are preserved.

The preview counts simultaneous connections in the file after removing duplicate starts. A disconnection at the next arrival time frees its place. Each new charger's proposed plug count is its observed peak, a lower bound if some plugs were never used. Check this against the physical installation. The site's proposed capacity sums all registered places, including chargers missing from this file, plus the new ones. A separate model capacity override can still limit forecasts. Days with arrivals and the date span use the pilot time zone. Gaps may indicate incomplete coverage.

For example, a file with one charger and two non-overlapping sessions suggests one plug. If the charger supports two simultaneous vehicles, set its plug count to two and preview again. Confirming saves the new registration and the accepted sessions together. No control event is sent.

The older multipart `POST /sessions/import_csv/{pilot_id}` uses a different format with semicolons and `DD.MM.YYYY HH:MM` timestamps, default UTC. It can create chargers. Keep these workflows separate.

For monthly deliveries, import new rows, freeze all completed history with `POST /forecaster/pilot/{pilot_id}/snapshots` and select that UUID in a new `calendar_only` recipe. A snapshot is immutable and pilot-specific. A session spanning the cutoff is excluded. No calls from the operator are needed between exports. A new snapshot takes effect only after a corresponding version is selected.

## How much history?

There is no common minimum for all models. Start with several complete weeks that include quiet days. More recurring weekdays help hour-specific estimates. For sparse sites, compare 60 or 120 minutes against finer historical bins. A short dataset can be insufficient for regression lags and chronological calibration. Reserve additional complete days for evaluation. Timestral requires the chosen context length **before** the first issue. Do not fill outages with invented zeroes.
