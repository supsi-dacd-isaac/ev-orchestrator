# Live connections or calendar only?

Choose the **data source** according to what the charging operator can supply. Separately, choose **when to run** the forecast. Both sources work on demand, with or without automatic scheduling.

See [five illustrated timelines](timing.md) for the same 00:00–00:15 interval with and without live data, including [what happens at 00:05](timing.md#live-at-0005).

| What the site can send | Set `job.options.input_mode` | What the operator sends after setup |
| --- | --- | --- |
| Only a file of past visits | [`calendar_only`](#calendar-only) | **Nothing between exports.** Send a new CSV when you want to update the model. |
| A reliable record of each plug-in and unplug | [`live`](#live-connections) | One session creation per connection and one update at disconnection. If freshness checks are enabled, also confirm completeness for the whole pilot, even on quiet days. |
| A live feed that occasionally stops | [`live` with a calendar fallback](#when-live-data-are-missing) | The same live messages. Keep a frozen history for the fallback. |
| Only a current count, e.g. “7 connected” | Use `calendar_only` until session events are available | The API does not accept a count or an array of connection ages as live input. |

**Example for a site with ten plugs.** If six vehicles stay connected from 08:00 to 09:00, leave their six sessions open. With a completeness check every 15 minutes, send four confirmations for the whole site at 08:15, 08:30, 08:45 and 09:00. Record any changes through each boundary first. In calendar-only mode there are zero feed calls, even if the timer generates four forecasts.

[Set up the pilot](#set-up-the-pilot) · [Train and activate](#train-and-activate) · [Request or read a forecast](#request-or-read-a-forecast) · [Interpret 14:00](#what-the-1400-point-means)

## What each model reads

| Model | With `live` | With `calendar_only` |
| --- | --- | --- |
| [`sim`](sim.md) | Current connections by charger. Optionally uses how long each vehicle has been connected. | Simulates earlier arrivals and departures to estimate the starting state, then simulates the forecast. |
| [`reg`](reg.md) | Current count, recent occupancy, energy from completed sessions, lags and historical patterns. Optional connection age groups. | Uses local time, weekday, configured calendar features and profiles learned from the frozen history. |
| [`reg_prob`](reg_prob.md) | Same data and point fit as `reg` with matching settings. Also estimates uncertainty. | Same calendar inputs as `reg`, with uncertainty estimated from historical errors. |
| [`timestral`](timestral.md) | Reconstructs 2, 4, 8 or 12 weeks of quarter-hour mean occupancy from sessions through the last grid boundary. | Requires live history for its own predictions. A separate `sim`, `reg` or `reg_prob` model can take over. |

**Use elapsed connection times** (`use_connection_ages`) requires no additional calls. The service subtracts each open session's `start_time` from the observation time. The simulator uses individual ages. Regressions count vehicles connected for less than 1 hour, 1 to under 4 hours, and 4 hours or longer. Turning this option off still leaves the current count available in live mode.

## Set up the pilot

**Cockpit.** Open **Forecast job → Guided setup**. Import completed sessions or reuse the existing history. At **Model → Data source**, choose **Calendar only** or **Live connections**. Set the model time zone and review the physical plug count. Choose holidays independently at **Calendar**. Live mode can use the same holidays as calendar-only mode. See [calendar settings](calendar.md).

**API.** Use a test pilot with one job. Set `EV_API` to the API root without a trailing slash, `PILOT` to its UUID and `EV_TOKEN` to a [Bearer token](../../README.md#authentication-and-roles). The examples use Bash, curl and jq. Use a trusted administrator account for setup and session writes. The pilot owner can report completeness, create snapshots and request forecasts. Keep administrative credentials on the integration server.

```bash
P="$EV_API/forecaster/pilot/$PILOT"
M="$P/management"
api() {
  curl --fail-with-body -sS -H "Authorization: Bearer $EV_TOKEN" \
    -H 'Content-Type: application/json' "$@"
}
api "$M" | jq '{active_version_id,model,options,enabled,predict_periodicity_minutes,capacity}'
api "$M/history" | jq '{sessions,open,stations,start,last}'
api "$EV_API/db/chargers" | jq --arg p "$PILOT" '.[] | select(.id_pilot==$p) | {id,name,plugs}'
```

### Load history for either mode

Use one row per completed connection. Include zero-energy visits, the real unplug time and final kWh. The **CSV uses charger names**. Live writes use charger **UUIDs**. For example, this row records a four-hour connection even though charging ended earlier.

```csv
id_charger;start_time;end_time;energy_delivered_kwh;end_charging_time
EV1;2026-03-02T08:10:00+01:00;2026-03-02T12:10:00+01:00;12.6;2026-03-02T10:00:00+01:00
```

Start with several representative weeks, including weekends. Reserve additional days for validation. A single example row is insufficient. See [history requirements and file limits](historical-data.md#how-much-history). Skip the import if the pilot already has the data. For unregistered chargers use [discovery and review](api.md#register-chargers-from-a-file). For registered names, preview `sessions.csv` first.

```bash
preview=$(jq -n --rawfile csv sessions.csv '{csv:$csv}' | api "$M/history" --data-binary @-)
printf '%s\n' "$preview" | jq '{accepted,duplicates,rejected,errors}'
```

After reviewing the counts and resolving all errors, import the same file. A changed digest requires another preview.

```bash
digest=$(printf '%s\n' "$preview" | jq -er 'select(.rejected==0 and .accepted>0) | .digest') &&
  jq -n --rawfile csv sessions.csv --arg confirmation "$digest" \
    '{csv:$csv,confirmation:$confirmation}' | api "$M/history" --data-binary @-
```

## Calendar only

1. Choose **Calendar only → Create snapshot**. This freezes all completed connections through the chosen cutoff. An open visit spanning that cutoff is excluded.
2. [Train and activate](#train-and-activate) using that snapshot. Each calculation uses the requested clock time and the fitted model. Live connections and feed confirmations are unnecessary.
3. [Generate a curve](#request-or-read-a-forecast) as needed or enable the timer. An incoming CSV alone does not change the active fit. For the next export, import new visits, take a new snapshot, train, validate and activate its version.

For the API, set `DATA_THROUGH` to the last instant covered by the export, with an offset, e.g. `2026-11-01T00:00:00+01:00`. A cutoff cannot be in the future. Use the same snapshot step when preparing a live fallback.

```bash
snapshot=$(jq -n --arg t "$DATA_THROUGH" '{data_through:$t}' |
  api "$P/snapshots" --data-binary @- | jq -er .snapshot_id)
options=$(jq -n --arg id "$snapshot" \
  '{input_mode:"calendar_only",snapshot_id:$id,calendar:{country:"BE"}}')
```

Continue to [train and activate](#train-and-activate). All remaining live feed steps can be skipped.

## Live connections

The service reads stored charging sessions each time it runs. A live job does not contact the chargers itself. A live update changes the input to the next calculation. It does not request a forecast or refit the model.

**If this pilot already runs charging control**, reuse the sessions created by its existing [event integration](../../README.md#charging-session). Do not write them twice. Add [completeness confirmations](#confirm-feed-completeness) if configured.

**For forecasting without charging control**, an administrator writes sessions through `/db/sessions`. These routes bypass charging decisions. Avoid `/events/vehicle_connected` and `/events/charging_update` for this purpose because they invoke a policy. No power sample, vehicle identifier or per-vehicle update every 15 minutes is required for this forecast feed.

| Send | Method and path | Frequency |
| --- | --- | --- |
| Charger UUID, plug-in time, initial session fields | [`POST /db/sessions`](#at-plug-in) | Once per arrival |
| Session ID, unplug time, final kWh, closed status | [`PUT /db/sessions/{session_id}`](#at-unplug) | Once per departure |
| Latest time fully covered by the feed | [`POST /forecaster/pilot/{pilot_id}/forecast_feed`](#confirm-feed-completeness) | Once per pilot per check, e.g. every 15 minutes when enabled |

Send changes as they happen or synchronize all of them before the next forecast, preserving the original times. A short visit entirely between two checks still needs both endpoints. A list of vehicles present at the check would miss it.

Choose the following options for a live model that skips a calculation if the last completeness confirmation is over 30 minutes old. Set up the feed before enabling the timer. If the integration cannot confirm completeness, omit `max_live_age_minutes` and read the [consequences](#when-live-data-are-missing).

```bash
options='{"input_mode":"live","use_connection_ages":true,"max_live_age_minutes":30,"on_stale":"skip","calendar":{"country":"BE"}}'
```

### At plug-in

Set `CHARGER_ID` to the registered charger UUID from setup and `CONNECTED_AT` to the observed timestamp including its offset. For each vehicle already connected when starting the integration, also supply its original plug-in time. Exclude visits already in the database.

```bash
session_id=$(jq -n --arg id "$CHARGER_ID" --arg t "$CONNECTED_AT" '{
  id_charger:$id, start_time:$t, active:true, energy_delivered_kwh:0,
  forecasted_energy_kwh:0, forecasted_energy_kwh_std:0,
  forecasted_duration_hours:0, forecasted_duration_hours_std:0,
  controlled_charging_points:0
}' | api "$EV_API/db/sessions" --data-binary @- | jq -er .id)
```

The zeroes initialize required session fields. Store the returned `id` against the operator's connection reference. There can be multiple simultaneous sessions on one charger. A repeated POST creates another record. Reconcile a lost response before retrying. Keep `end_time` unset until unplugging, including when the battery is full.

### Optional live power

Connection events alone support occupancy persistence. If an existing charging integration records actions, reuse them. The forecast reads `current_power_kw` from the latest action for the session. A forecast-only operator with no power measurement can skip this step. Avoid substituting the rated charger power or a zero for a missing reading.

For a forecast-only site an administrator can record a real measurement with `POST /db/actions` using the session UUID. For example, suppose the preceding 15-minute average was 11 kW, the session has delivered 4.2 kWh and the vehicle is still charging. The two probability fields are required by the action schema and unused by persistence. This database endpoint stores a record without requesting a control decision. Use a single writer and avoid duplicating actions recorded by the controller.

```bash
jq -n --arg session "$session_id" --arg t "$MEASURED_AT" '{
  id_cs:$session, current_time:$t, current_power_kw:11,
  energy_delivered_kwh:4.2, is_fully_charged:false,
  probability_disconnection:0, cumulative_duration_probability:0
}' | api "$EV_API/db/actions" --data-binary @-
```

Use an offset-aware `MEASURED_AT` and actual readings. To use the last power for a projection, deliver the reading before forecast generation and within the [accepted age](#what-happens-during-the-gap). Continue to report feed completeness separately.

### Supply readings for a live interval in progress

In the [preview's 00:05 example](timing.md#live-at-0005), record a cumulative kWh reading at 00:00 for each vehicle already charging, then another at 00:05 before the calculation. For a vehicle arriving at 00:03, the session starts at zero. Report any final session total at unplug. Use a common time across chargers and send [the feed confirmation](#confirm-feed-completeness) after delivering the events.

If the controller already records these measurements, reuse them. In a forecast-only integration, an administrator can record readings via `POST /db/actions` with `id_cs`, `current_time` and the **cumulative** `energy_delivered_kwh` for the session alongside the other required action fields. The charging controller's `charging_update` event uses **incremental** kWh, which the service accumulates before saving. Avoid sending both for the same sample. Never invent a meter reading to fill a gap. Occupancy can still use the plug-in and unplug events when the model must supply the entire energy forecast.

### At unplug

Use the saved `session_id` for this connection. Set `DISCONNECTED_AT` to the physical unplug time and `FINAL_KWH` to the numeric total for this visit, including zero when applicable.

```bash
jq -n --arg t "$DISCONNECTED_AT" --argjson kwh "$FINAL_KWH" \
  '{end_time:$t,energy_delivered_kwh:$kwh,active:false}' |
  api "$EV_API/db/sessions/$session_id" -X PUT --data-binary @-
```

If known, include `end_charging_time` separately. An omitted `duration` is derived from the connection endpoints when the forecaster reads the session. If supplied, use elapsed connection hours. Setting only `active:false` leaves the visit open for forecasting because the worker uses `start_time` and `end_time`.

### Confirm feed completeness

After saving **all** changes for the pilot through `VALID_AT`, send one confirmation for that pilot if freshness checks are configured. For a 15-minute issue cadence a practical choice is every 15 minutes, including intervals with no events. Set `VALID_AT` to the latest verified time with an offset, never beyond now or earlier than the previous confirmation. For example, `{"valid_at":"2026-11-03T14:00:00+01:00"}` means all arrivals and departures through 14:00 have been delivered.

```bash
jq -n --arg t "$VALID_AT" '{valid_at:$t}' | api "$P/forecast_feed" --data-binary @-
```

This call records a single timestamp, called the **watermark**. It creates no sessions, clears no connections and triggers no prediction. If delivery stops, stop advancing the timestamp. Backfill missed arrivals and departures before resuming confirmations. A timer does not wait for a new confirmation. When message order matters, write the changes, confirm completeness and then [request a forecast](#request-or-read-a-forecast).

| Example timeline for one charger | Calls |
| --- | --- |
| 13:45, feed complete and site empty | POST `forecast_feed` for 13:45. Optionally POST `forecast` to calculate the point ending at 14:00 and the next 95 points. |
| 13:54, vehicle plugs in | POST `/db/sessions` once. Save the session ID. |
| 14:00, still connected | POST `forecast_feed` for 14:00. A new current forecast starts at 14:15. |
| 14:08, vehicle unplugs | PUT `/db/sessions/{session_id}` with end time and total kWh. |
| 14:15, no other vehicles | POST `forecast_feed` for 14:15. The site is known to be empty. |

## When live data are missing

| Condition | Scheduled calculation | On-demand POST |
| --- | --- | --- |
| No `max_live_age_minutes` | Uses stored data even if the feed stopped | Same for the current forecast. Missing unplug events can leave vehicles connected indefinitely. |
| Confirmation missing or older than the configured threshold, action `skip` | No new publication. The last successful curve stays available. | HTTP 409 with `stale_live_feed` for a current request |
| Fresh live state, first interval starts within the persistence limit | Carries connections forward to the interval start | Same when `forecast_at` is supplied |
| Gap exceeds the limit and no fallback exists | An enabled schedule with this lead is rejected | HTTP 409 with `future_live_data_unavailable` |
| Stale feed or excessive gap with a configured calendar fallback | Uses the frozen model | Uses the frozen model and reports the reason |

In **Feed freshness**, set **Maximum age (minutes)**, choose **Use frozen profile**, select a fallback model and create or select a snapshot. For the API, run the [snapshot step](#calendar-only), then use the following live options in place of the skip example.

```bash
options=$(jq -n --arg id "$snapshot" '{
  input_mode:"live", use_connection_ages:true, calendar:{country:"BE"},
  max_live_age_minutes:30, on_stale:"calendar_only",
  fallback_kind:"reg", snapshot_id:$id
}')
```

The training worker prepares both models. The fallback uses the history through the **snapshot cutoff**. Inspect `forecast_context.requested_model`, `model`, `input_mode`, `reason` and `state_valid_at`. A fresh confirmation restores live operation for the next current forecast. Missing model files and insufficient Timestral history are separate failures. This fallback only handles unavailable live inputs.

## Train and activate

In the cockpit, train and validate first. At **Activate**, leave **Enable automatic forecasting** unchecked for on-demand use alone, or set **Issue interval (minutes)** to 15 for automatic generation as well. Confirm the switch.

For the API, run **one** of the `options` examples above. This example trains `reg_prob` with all available completed history in the selected mode. Set `end` outside `job` to reserve a [validation period](validation.md). Timestral has [different preparation requirements](timestral.md).

```bash
version=$(jq -n --argjson opts "$options" '{
  label:"Site forecast", job:{
    kind:"reg_prob", timezone:"Europe/Brussels", freq:"15min", horizon:96, options:$opts
  }
}' | api "$M/train" --data-binary @- | jq -er .id)
api "$M/operations/$version" | jq '{id,status,summary}'
```

Repeat **only the GET** until `status` is `ready` or `failed`. Check the session count and dates. Use the [training and backtest example](examples/candidate.py) for a full comparison. The training ID becomes the version ID. A backtest has a separate ID.

After reviewing the candidate, inspect the active version and timer. The following switch **changes the active model** and turns the timer **off**. Set `automatic=true` to issue every 15 minutes as well. A changed model or timer returns HTTP 409. Review again before retrying.

```bash
current=$(api "$M")
printf '%s\n' "$current" | jq '{active_version_id,enabled,predict_periodicity_minutes}'
```

```bash
automatic=false
activation=$(printf '%s\n' "$current" | jq -e --arg id "$version" --argjson auto "$automatic" '
  select(any(.operations[]; .id==$id and .kind=="train" and .status=="ready")) |
  {version_id:$id,expected_active:.active_version_id,
   expected_schedule:{enabled,predict_periodicity_minutes},
   schedule:{enabled:$auto,predict_periodicity_minutes:15}}') &&
  api "$M/activate" -d "$activation"
```

Activation does not generate a curve immediately. With zero lead, the scheduler checks for changes once per minute and issues 15-minute forecasts at **:00, :15, :30 and :45**, starting with the next boundary after registration. See [automatic forecast times](training.md#automatic-forecast-times). To change the data source of a managed version, train and activate a new candidate. To change only the existing timer's enabled flag, PATCH `$P/forecast_job` with `{"enabled":true}` or `{"enabled":false}`.

## Generate before the interval starts

In **Forecast job → Overview**, set **Automatic forecasts** to every 15 minutes and **Generation lead (minutes)** to 5. For a live job leave **Live persistence limit (minutes)** at 15. Check the preview and save. The same controls are in **Guided setup → Activate**. The API must expose both fields in `GET /management`. Older deployments such as v0.3.1 lack these controls.

| How the forecast starts | Calculation | First interval | First point | Gap to project with a live feed |
| --- | --- | --- | --- | --- |
| Timer, zero lead | 15:45 | 15:45–16:00 | 16:00 | None |
| Timer, 5 minutes early | 15:40 | 15:45–16:00 | 16:00 | 5 minutes |
| Manual request for 16:15 | 15:59 | 16:00–16:15 | 16:15 | 1 minute |

These examples assume immediate execution. The lead is relative to the **start** of the first interval. A request for 16:15 at 15:59 never waits for 16:00. An empty POST always generates the current curve, independently of the timer.

To update just the schedule with the API, reuse the active version and the previous schedule, including the retraining setting. Both IDs are null for a direct job. If another operator edits the schedule first, read it again and review the changes before retrying.

```bash
timing=$(api "$M" | jq -e '
  select(has("issue_lead_minutes") and has("live_persistence_minutes"))
  | .active_version_id as $id
  | {enabled, predict_periodicity_minutes, issue_lead_minutes,
     live_persistence_minutes, retrain_days} as $old
  | {version_id:$id, expected_active:$id, expected_schedule:$old,
     schedule:($old + {enabled:true, predict_periodicity_minutes:15,
                       issue_lead_minutes:5, live_persistence_minutes:15})}') &&
  api "$M/activate" -d "$timing"
```

### What happens during the gap

Keep sending [live events](#live-connections) and completeness confirmations normally. No extra API call is required. The service checks feed freshness independently. With usable data, it holds the known vehicles connected up to the first interval start and advances their connection ages. From there the selected model predicts arrivals, departures and demand normally. The projection stays in memory and creates no session or meter readings.

- For each open session the service uses the most recent power available at calculation time. A connection reading is instantaneous. A charging update provides the preceding quarter-hour average as an estimate. Readings older than `max_live_age_minutes` (15 minutes if unset), invalid readings and missing values are unknown. A vehicle that finished charging remains connected at zero power.
- An 11 kW vehicle projected for one minute accounts for 11/60 ≈ 0.183 kWh **before** the first interval. `sim` adjusts the remaining session energy. `reg` and `reg_prob` use the projected count and, if enabled, ages. Their energy history uses completed sessions only. Timestral extends the occupancy history and returns no energy. Gap energy never contributes to the first forecast point.
- Inspect `forecast_context.persistence` when a projection was applied. `observed_at`, `projected_until` and `minutes` describe the gap. `connections` and `power_sources` show coverage. `known_power_kw` and `known_energy_kwh` sum only known readings. They are null when all connected vehicles lack valid power. With no connected vehicles both are zero.

## Request or read a forecast

| Goal | API relative to `/forecaster/pilot/{pilot_id}` | Effect |
| --- | --- | --- |
| Generate now, even with scheduling off | `POST /forecast` with `{}` | Publishes a new current forecast. Leaves the timer unchanged. |
| Calculate now with a specified first point | `POST /forecast` with `{"forecast_at":"2026-12-18T14:00:00+01:00"}` | Returns a separate curve. Leaves the operational series unchanged. |
| Follow a request | `GET /forecast/{request_id}` | Retrieves only that request. |
| Read the latest published result | `GET /total_occupancy` and `GET /total_energy` | Starts no calculation. May return an older version or `[]`. |

In **Overview → Generate forecast now**, leave **First point** empty for publication. For an API request use `{}` below, or replace it with the specified-time body and adjust the date and offset. The default and maximum wait is **30 seconds**. HTTP 202 means work continues. Follow the returned ID with GET, without repeating POST. See the [API response and error codes](api.md#generate-on-demand).

```bash
request_forecast() {
  local reply id
  reply=$(api "$P/forecast" -d "$1") || return 1
  id=$(printf '%s\n' "$reply" | jq -er .request_id) || return 1
  while printf '%s\n' "$reply" | jq -e '.status=="queued" or .status=="running"' >/dev/null
  do
    sleep 2
    reply=$(api "$P/forecast/$id") || return 1
  done
  printf '%s\n' "$reply" | jq '{run_at,origin_time,forecast_context,count:(.points|length),first:.points[0],last:.points[-1]}'
}
request_forecast '{}'
# At 15:59 in Brussels on this winter date, request 16:00–16:15 as the first interval.
request_forecast '{"forecast_at":"2026-12-18T16:15:00+01:00"}'
```

For a scheduled feed, the consumer can simply read the latest series. Check the origin, version, effective mode and first timestamp. The two reads can straddle a new publication. Use the single POST result when both quantities must come from one specific request.

```bash
api "$P/total_occupancy" | jq '.[0]'
api "$P/total_energy" | jq '.[0]'
```

## What the 14:00 point means

With a 15-minute step, **14:00 covers [13:45, 14:00)**. A plug-in exactly at 14:00 belongs to the next interval. In the [live example](#confirm-feed-completeness), the car contributed 6/15 = **0.4 vehicles** to the measured average, even though one vehicle was still connected at 14:00. This average is the quantity the model predicts. The instantaneous count can be an input.

- `occupancy` and its quantiles represent the interval mean and stay within zero and simultaneous plug capacity.
- `energy_kWh` is the total energy for the same interval. With 2 kWh in 15 minutes the mean power is 2 ÷ 0.25 = 8 kW. The response omits a redundant power field. With other step widths divide by the actual duration in hours. When training regressions from session totals, energy is allocated uniformly over the connection. This is an estimate. Timestral returns null energy.
- The 96 points from 14:00 to 13:45 the next day cover 24 hours starting at 13:45, assuming no clock change. To cover the 24 hours **starting at 14:00**, request a first point of **14:15**. Specify a UTC offset and align the timestamp to the output grid.
- For a 14:00 first point the required origin is 13:45. At 13:30 the default 15-minute limit allows projection to 13:45 with a fresh feed. At 13:45 a current request can use the live feed. For historical evaluation use a [backtest](validation.md).

[API reference](api.md) · [Training settings](training.md) · [Model upgrade and timestamp conventions](README.md#interpreting-a-forecast-point)
