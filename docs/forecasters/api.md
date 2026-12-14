# HTTP API and worked example

Use [authentication](../../README.md#authentication-and-roles) and an administrator account for management. Use a test pilot with registered chargers, a job and historical observations. Set `EV_API` to the service root including any proxy prefix. Set `EV_TOKEN` in the process environment from a secure session and `PILOT` to the pilot UUID. Avoid putting tokens in scripts, logs or URLs.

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
| POST | `/history` | `{"csv":"…"}` previews. Repeat with `"confirmation":"<digest>"` to import. Inspect accepted, duplicates, rejected, errors and imported counts. |
| POST | `/holidays` | `{"country":"CH","subdivision":"TI","year":2025}` returns a date-to-name map |
| POST | `/train` | [Training body](training.md). HTTP 202 with a training operation. Its ID becomes the version ID. |
| POST | `/backtest` | [Evaluation body](validation.md). HTTP 202 with a separate backtest ID. |
| GET | `/operations/{id}` | Status, configuration and summary. Poll queued or running work. Inspect the error for failed work. |
| GET | `/operations/{id}/series/{index}` | A ready evaluation issue by zero-based index. Each point includes timestamp, actual, forecast, low, high and quantiles. |
| POST | `/published` | `{"run_at":"<exact time from issues>"}` returns an operational curve and reconstructed actuals. Future actuals are null. |
| POST | `/activate` | `{"version_id":"<ready training UUID>","expected_active":null}` for a first switch. Supply the current ID on subsequent changes. A null target restores original model settings. |

HTTP 403 indicates insufficient rights, 404 an unknown operation, issue or index, 409 a configuration conflict and 422 invalid input. A 202 response can still lead to a failed operation. The overview lists up to 100 recent operations plus the active fit, 100 snapshots and 96 issue times. Keep operation IDs for older results.

## Pilot routes

The following suffixes are relative to `/forecaster/pilot/{pilot_id}`. Configuration, snapshot and feed writes require a permitted owner or administrator. Forecast reads require authentication.

| Method | Suffix | Meaning |
| --- | --- | --- |
| POST | `/snapshots` | `{"data_through":"2025-04-01T00:00:00+02:00"}` or `{}` for now. Returns `snapshot_id`, `available_from`, cutoff and count. |
| POST | `/forecast_feed` | `{"valid_at":"2025-04-01T12:15:00+02:00"}` confirms a complete feed. |
| PATCH | `/forecast_job` | `{"enabled":true}` enables the schedule. For unmanaged jobs the supplied `options` object replaces previous options. |
| GET | `/total_occupancy?tz=UTC` | Latest published curve with `timestamp`, `origin_time`, `occupancy`, optional `quantiles` and `forecast_context` |
| GET | `/total_energy?tz=UTC` | Latest published `energy_kWh` by target, null for Timestral |

```sh
api "$P/total_occupancy?tz=UTC"
api "$P/total_energy?tz=UTC"
```

The default response zone is the pilot zone. An empty array means there are no published rows. The latest available issue can predate the current version or a skipped run. Check `origin_time`, `forecast_context.version_id`, `model`, `input_mode` and `reason`. Quantiles use string keys such as `"0.1"` and `"0.9"` and can be fractional. The energy endpoint returns point values. These reads never start training, issue a forecast or trigger a charging decision.
