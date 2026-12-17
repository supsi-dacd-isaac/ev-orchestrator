# HTTP API and worked example

**Integrating a charging operator?** Follow the [live and calendar-only walkthrough](integration.md) for the call order, data fields, confirmation cadence, activation and first prediction. The input source and the automatic timer are independent.

Use [authentication](../../README.md#authentication-and-roles) and an administrator account for management. Use a test pilot with exactly one job. Register chargers and import history before training. Set `EV_API` to the service root including any proxy prefix. Set `EV_TOKEN` in the process environment from a secure session and `PILOT` to the pilot UUID. Avoid putting tokens in scripts, logs or URLs.

```sh
P="$EV_API/forecaster/pilot/$PILOT"
M="$P/management"
api() { curl --fail-with-body -sS -H "Authorization: Bearer $EV_TOKEN" -H 'Content-Type: application/json' "$@"; }
api "$M"
api "$M/history"
api "$M/holidays" -d '{"country":"BE","year":2025}'
```

Run [candidate.py](examples/candidate.py) from the repository root to train, poll, evaluate and read the first prediction. Replace the dates with a complete historical interval available on the pilot.

```sh
uv run --locked python docs/forecasters/examples/candidate.py \
  --pilot "$PILOT" --kind reg_prob --minutes 30 \
  --cutoff 2025-04-01T00:00:00+02:00 --end 2025-04-08T00:00:00+02:00
```

Add `--csv sessions.csv` to preview a [file](historical-data.md) and exit. Add `--import-history` only to commit the reviewed file and then continue to training. With `--snapshot UUID` the script uses frozen history. Choose `--kind timestral` for the 123M model with two weeks of live history. The script leaves the active version and scheduling unchanged.

## Management routes

All paths below are relative to `/forecaster/pilot/{pilot_id}/management`. Each request requires an administrator. IDs are scoped to a pilot. Supply one job per pilot.

| Method | Suffix | Request and result |
| --- | --- | --- |
| GET | empty | Current version, enabled flag, capacity, settings, last result, estimated next run, recent operations, snapshots and published issue times |
| GET | `/history` | Completed and open session counts, dates, station count, arrival matrix by local weekday/hour and up to 14 days of presence |
| POST | `/history` | `{"csv":"…"}` previews. Repeat with `"confirmation":"<digest>"` to import. Include `"discovery": {}` to propose registrations. Inspect the counts and plan before committing. |
| POST | `/holidays` | `{"country":"CH","subdivision":"TI","year":2025}` returns a date-to-name map |
| POST | `/train` | [Training body](training.md). HTTP 202 with a training operation. Its ID becomes the version ID. |
| POST | `/backtest` | [Evaluation body](validation.md#choosing-the-first-issue). HTTP 202 with a separate backtest ID. Earlier starts are accepted. Check `config.warning` and `config.issues_before_cutoff` before interpreting scores. |
| GET | `/operations/{id}` | Status, configuration and summary. Poll queued or running work. Inspect the error for failed work. |
| GET | `/operations/{id}/series/{index}` | A ready evaluation issue by zero-based index. Each point includes timestamp, actual, forecast, low, high and quantiles. |
| POST | `/published` | `{"run_at":"<exact time from issues>"}` returns an operational curve and reconstructed actuals. Future actuals are null. |
| POST | `/activate` | `{"version_id":"<ready training UUID>","expected_active":null}` for a first switch. Supply the current ID on subsequent changes. A null target restores original model settings. Optionally set the forecast timer and independent [retraining interval](training.md#automatic-retraining) in the same transaction. |
| DELETE | `/versions/{version_id}` | Permanently remove an inactive training version and its local files. Use the training UUID. [Deletion example and safeguards](#delete-an-inactive-version). |

HTTP 403 indicates insufficient rights, 404 an unknown operation, issue or index, 409 a configuration conflict and 422 invalid input. A 202 response can still lead to a failed operation. The overview lists up to 100 recent operations plus older ready versions and incomplete deletions, 100 snapshots and 96 issue times. Keep operation IDs for older results.

Use `GET /management` to read `step_minutes`, `issue_lead_minutes` (default 0), `live_persistence_minutes` (default 15) and `next_estimate` (dispatch). Send both timing fields inside `schedule` and their previous values inside `expected_schedule` to `POST /management/activate`. Omitted timing settings retain their existing values. A conflicting previous value returns HTTP 409. See the [complete schedule example](integration.md#generate-before-the-interval-starts) and [timing constraints](training.md#generation-lead-and-live-persistence).

### Delete an inactive version

In the cockpit, open **Forecast job → Overview → Other forecasters**. Click **Delete**, check the name and short ID, then choose **Confirm deletion**. To remove the active model, first activate a replacement. Turning off automatic forecasts keeps the model active for on-demand requests.

For an administrator integration, check that `GET management` returns `version_deletion: true`. List inactive candidates and review their full IDs before making a request.

```sh
api "$M" | jq '.active_version_id as $active | .operations[]
  | select(.kind == "train" and .status == "ready" and .id != $active)
  | {id, label: .config.label, model: .config.job.kind, created_at}'
```

Set `VERSION` to the reviewed training UUID. This request has no body and takes effect immediately.

```sh
api -X DELETE "$M/versions/${VERSION:?Set the inactive training UUID first}"
```

HTTP 200 returns `{"deleted_version_id":"<UUID>"}`. The service removes the training record and its private model files, including any calendar fallback. Shared Timestral weights, session history, snapshots, published forecasts, on-demand results and completed backtests remain available. The pilot job, active version and schedule are unchanged. Deleting the whole job via `/db/forecast_jobs` is a separate operation.

The API checks the pilot and job again under lock. An active version, unfinished training or a queued or running backtest for that version returns 409. Unknown IDs, deleted versions and backtest IDs return 404. On a storage error (503), check the [shared volume](deployment.md), refresh the overview and retry the same deletion. A version marked `deleting` cannot be activated or evaluated again.

## Live session writes

Both writes below use the service root, outside the pilot prefix. They require an administrator. Match the registered charger UUID to the pilot with `GET /db/chargers`. A pilot owner can report completeness but needs an administrator integration to perform these writes.

| When | Method and absolute path | Payload |
| --- | --- | --- |
| Vehicle plugs in | `POST /db/sessions` | [Open session](integration.md#at-plug-in) with `id_charger`, actual start and required initial fields. Save the response `id`. |
| Vehicle unplugs | `PUT /db/sessions/{session_id}` | [Close session](integration.md#at-unplug) with actual `end_time`, total `energy_delivered_kwh` and `active:false`. |

Existing control integrations already write sessions. For a forecast-only site these database writes avoid policy execution. Calendar-only sites skip both calls.

## Pilot routes

The following suffixes are relative to `/forecaster/pilot/{pilot_id}`. Configuration, snapshot and feed writes require a permitted owner or administrator. Forecast reads require authentication.

| Method | Suffix | Meaning |
| --- | --- | --- |
| POST | `/snapshots` | `{"data_through":"2025-04-01T00:00:00+02:00"}` or `{}` for now. Returns `snapshot_id`, `available_from`, cutoff and count. |
| POST | `/forecast_feed` | `{"valid_at":"2025-04-01T12:15:00+02:00"}` confirms a complete feed after all session writes, including intervals without events. It stores no sessions. |
| POST | `/forecast` | [Generate now](#generate-on-demand) with `{}` or set `forecast_at` for a separate curve. Optional `wait_seconds` from 0 to 30. |
| GET | `/forecast/{request_id}` | Owner or admin. Read this specific request. HTTP 202 while pending. |
| PATCH | `/forecast_job` | `{"enabled":true}` enables the schedule. For unmanaged jobs the supplied `options` object replaces previous options. |
| GET | `/total_occupancy?tz=UTC` | Latest published curve with `timestamp`, `origin_time`, `occupancy`, optional `quantiles` and `forecast_context` |
| GET | `/total_energy?tz=UTC` | Latest published `energy_kWh` by target, null for Timestral |

```sh
api "$P/total_occupancy?tz=UTC"
api "$P/total_energy?tz=UTC"
```

The default response zone is the pilot zone. An empty array means there are no published rows. The latest available issue can predate the current version or a skipped run. Check `origin_time`, `forecast_context.version_id`, `model`, `input_mode` and `reason`. Quantiles use string keys such as `"0.1"` and `"0.9"` and can be fractional. The energy endpoint returns point values. These reads never start training, issue a forecast or trigger a charging decision.


## Reading timestamps

Each timestamp marks the **end** of an interval. The point labelled 14:00 on a quarter-hour grid covers 13:45 up to 14:00. Occupancy is the sum of connected vehicle-minutes divided by 15. A vehicle present for the full interval and another present for six minutes give 1.4 vehicles. Energy is the kWh delivered in that same interval. A 2 kWh delivery is reported as 2 kWh. No power column is emitted. Timestral provides only occupancy. Other output frequencies use their own step duration.

The first point ends one step after the origin. A 96-point curve starting at 14:00 therefore describes 24 hours from 13:45 through 13:45 the following day in the absence of a clock change. Intervals have constant elapsed duration across changes of UTC offset. Live counts at the issue time can still be inputs. A vehicle can disconnect during the next interval, so that count is not a lower bound on the interval average.

For new curves, `forecast_context.interval_label` is `end`, `interval_minutes` gives the width and `occupancy_aggregation` is `time_weighted_mean`. The field `energy_aggregation` is `sum_kWh` when energy is available and null for Timestral. Rows without these fields may use older conventions. To convert total kWh to mean kW, multiply by `60 / interval_minutes`.

See [the same first point requested at three different times](timing.md#api-examples) and [which inputs are available five minutes into an interval](timing.md#live-at-0005).

**Live first interval (preview).** For an interval in progress on either a scheduled or a manual run, `forecast_context.first_interval` describes which parts of the first point came from observations. Occupancy uses `vehicle_minutes` over `observed_minutes`. Energy uses `measured_energy_kwh` over `energy_observed_minutes`, which can be shorter. A null measured value means the model supplied all the energy. A measured zero is valid. Timestral omits the energy fields. The API has already adjusted the point and quantiles. Consumers should use them directly. See the [worked example and response fields](timing.md#verify-the-first-point).

## Generate on demand

An administrator or the pilot's authenticated owner (user or user-adv) can run the configured job even when the schedule is off. Guest access is excluded. The inference worker consumes the normal `celery` queue. No changes to charging control, automatic scheduling, model selection or training candidates are made. Legacy jobs can still build a missing artifact from their session history. Managed versions use the activated fit.

Use the `api` helper and `P` from the beginning of this page. For a fresh operational forecast, send an empty POST. After success the same issue is available through the latest-curve endpoints until another issue supersedes it.

```sh
api "$P/forecast" -d '{}'
```

For a specific **first point**, send an ISO 8601 timestamp with an explicit offset. For example, choose a future date and the correct local offset for the site.

```sh
api "$P/forecast" -d '{"forecast_at":"2026-12-18T14:00:00+01:00","wait_seconds":30}'
```

With a 15-minute output grid and 96 steps, the first timestamp is 14:00 and the last is 13:45 the next day (assuming no clock change). The request runs immediately. Its curve is stored separately under its request ID, preserving the current operational forecast. The timestamp must lie on the configured grid. Historical starts require a managed version and inputs available at the requested origin. Use a backtest for historical evaluation.

| Input situation | Result |
|---|---|
| Calendar only | Compute using the selected frozen history and calendar at the requested times. |
| Live, next step | Use the available live state with the job's usual freshness rules. |
| Live, future start within `live_persistence_minutes` | [Project the current state](integration.md#what-happens-during-the-gap) to the first interval start. See `forecast_context.persistence`. |
| Live, future start beyond the limit | Use the configured calendar fallback. Without one, return HTTP 409 and `future_live_data_unavailable`. |
| Missing or stale watermark | Follow the existing skip or fallback setting. |

Check `forecast_context.requested_model`, `model`, `input_mode` and `reason` for fallback use. A skip never substitutes an older forecast. The optional `expected_active` UUID guards against requesting a model after another operator switches it. Supply JSON null to require an unmanaged job.

**Response and polling**

- HTTP 200 returns `status: ready`, `request_id`, `pilot_id`, actual `run_at`, grid `origin_time`, `forecast_context` and ordered `points` with `timestamp`, `occupancy`, `energy_kWh`, occupancy `quantiles` and `energy_quantiles` (kWh, for `reg_prob`). Fields unavailable for that model are null. Times are returned in the pilot zone.
- The default and maximum wait are 30 seconds. Set `wait_seconds` to 0 for immediate acknowledgement. A pending HTTP 202 carries `request_id`, `pilot_id`, `status` and a `Retry-After` header. Poll the returned ID on the same pilot. The worker has five minutes to complete. A slow or missing worker can return HTTP 503. Allow the client and intermediary timeouts to exceed the requested wait.
- Concurrent identical requests share the same in-flight calculation. A conflicting in-flight request, model switch or unavailable input returns HTTP 409. An invalid grid time, missing offset or out-of-range wait returns HTTP 422. Only the job's configured model and horizon are used.

```sh
reply=$(api "$P/forecast" -d '{"wait_seconds":0}')
id=$(printf '%s' "$reply" | jq -er .request_id)
while printf '%s' "$reply" | jq -e '.status=="queued" or .status=="running"' >/dev/null
do
  sleep 2
  reply=$(api "$P/forecast/$id") || break
done
printf '%s\n' "$reply" | jq .
```

## Register chargers from a file

An administrator can preview a [UTF-8 session file](historical-data.md#periodic-file) on a pilot with no chargers. Use the shell helper above and `jq`. The first request only reads the file and the pilot.

```sh
preview_file() {
  jq -n --rawfile csv sessions.csv --argjson discovery "$1" \
    '{csv:$csv, discovery:$discovery}' | api "$M/history" --data-binary @-
}
preview_file '{}'
```

Inspect `accepted`, `duplicates`, `rejected`, `errors` and `plan`. Each station has a source identifier, target name, optional existing ID, observed peak, session count and proposed settings. For example, use the following mapping if the file contains EV1 and the physical unit has two plugs. The site coordinates apply to all new chargers. An existing match keeps its own settings.

```sh
settings='{"latitude":46.0,"longitude":8.9,"edits":[{"source":"EV1","name":"North","plugs":2,"type":"AC","nominal_power":22}]}'
review=$(preview_file "$settings")
printf '%s\n' "$review" | jq .
```

Only after checking that preview, submit the same file and settings with the returned digest.

```sh
digest=$(printf '%s\n' "$review" | jq -er 'select(.rejected == 0 and .accepted > 0) | .digest') &&
  jq -n --rawfile csv sessions.csv --argjson discovery "$settings" --arg confirmation "$digest" \
    '{csv:$csv, discovery:$discovery, confirmation:$confirmation}' | api "$M/history" --data-binary @-
```

A changed plan or stale digest returns HTTP 422. Preview again before retrying. Check `imported` and `created` in the response. New chargers inherit the pilot owner and have no explicit control policy. Defaults are the observed peak for plugs, AC, 11 kW and placeholder coordinates (0, 0). Verify or replace these placeholders. The operation leaves scheduling and the active version unchanged. Omitting `discovery` keeps the existing registered-name-only import.
