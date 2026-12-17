# When does the forecast start?

**To forecast 00:00–00:15, set the first point to 00:15.** You can run the calculation before midnight, at midnight or, for an update, at 00:05. The time you run it changes which measurements the model can use. The first point still covers the same 15 minutes.

[Calendar only](#calendar-only) · [Live at 23:55](#live-at-2355) · [Live at midnight](#live-at-midnight) · [Live at 00:05](#live-at-0005) · [API examples](#api-examples)

> **Availability.** The early and late **live** examples describe features introduced in v0.3.2-rc.1. The early run requires an API that reports `issue_lead_minutes` and `live_persistence_minutes` in `GET /forecaster/pilot/{pilot_id}/management`. For an interval in progress, look for `forecast_context.first_interval` in the response. [v0.3.1](https://github.com/supsi-dacd-isaac/ev-orchestrator/blob/v0.3.1/docs/forecasters/api.md#generate-on-demand) can run early with calendar data. When a live interval starts in the future, that version uses a configured calendar fallback or returns HTTP 409. At 00:05 it estimates the entire first interval without replacing its elapsed part with measurements.

![Three runs for the same 00:15 point. At 23:55 the live state is projected for five minutes, at midnight no projection is needed, and at 00:05 five minutes have elapsed.](figures/forecast-clock.svg)

## How to read the clock

All examples use a fictitious site in UTC, 15-minute steps and a fixed first point. The live examples assume a complete, up-to-date feed. The blue markers show when the worker starts each calculation. A scheduled dispatch or an HTTP request can happen earlier if the worker is busy.

| Time | Where to find it | What it means |
| --- | --- | --- |
| 23:55, 00:00 or 00:05 | `run_at` | When the calculation starts in these examples |
| 00:00 | `origin_time` | Start of the first interval |
| 00:15 | `forecast_at` in the request and `points[0].timestamp` in the response | End of the first interval |
| 00:00 the next day | `points[95].timestamp` | End of the 96th interval, 24 hours after the origin |

The first point estimates **mean connected vehicles** and **total kWh** from 00:00 up to, but excluding, 00:15. A vehicle arriving at exactly 00:15 contributes to the following interval. Timestral forecasts occupancy only.

## Calendar only

![Three calculation times use the same frozen session history and the calendar for the target interval. A live arrival at 00:03 is never an input.](figures/calendar-only.svg)

The site supplies a file of completed visits. With the same version, frozen history and calendar, `sim`, `reg` and `reg_prob` use the same information in all three runs. They can use the target weekday and configured holidays even when the calculation starts on the previous day. The simulator estimates a starting state from historical patterns. No charger event is required at midnight.

A new plug-in at 00:03 cannot affect the 00:05 calculation in this mode. To incorporate visits from a later export, [refresh the snapshot and train a new version](integration.md#calendar-only).

## Live at 23:55

![At 23:55 two cars are plugged in. The service holds their state for five minutes until 00:00. At 6 kW in total the projected energy is 0.50 kWh, before the first forecast interval.](figures/live-early.svg)

Vehicle A plugged in at 23:45 and draws 6 kW at 23:55. Vehicle B plugged in at 23:50 and has finished charging but remains connected. For the five minutes **before** midnight, the service assumes no arrivals or departures. Their connection ages advance from 10 and 5 minutes to 15 and 10 minutes. From midnight the model can predict changes again.

The projection uses a recent power reading where available. In this example, (6 + 0) × 5/60 = **0.50 kWh** belongs to the preceding interval. Missing power stays unknown. The service creates no synthetic meter readings or sessions.

| Model | How the projected state affects the calculation |
| --- | --- |
| `sim` | Starts from the open sessions, advances their ages if enabled and accounts for projected consumption in the remaining energy. |
| `reg`, `reg_prob` | Use the projected count and optional age groups. The energy input still comes from completed sessions. |
| Timestral | Extends open connections to midnight when computing the last quarter-hour mean. It never receives a separate current count or power reading. |

For a **scheduled** run, set a 15-minute issue interval and **Generation lead** of 5 minutes. Dispatches fall at :10, :25, :40 and :55. The lead is measured **back from the interval start**. For example, the 15:40 run predicts 15:45–16:00 first and labels that point 16:00. A zero lead keeps dispatches at :00, :15, :30 and :45.

The **Live persistence limit** applies to both scheduled and on-demand forecasts. Its preview default is 15 minutes. At 23:55 a limit of 5 suffices. At 23:40 the gap to midnight is 20 minutes. With the default limit the service needs a calendar fallback for that start. Without one it rejects the on-demand request with `future_live_data_unavailable` (HTTP 409) and prevents enabling a schedule with that lead. Setting the limit to zero disables projection. [Feed freshness](integration.md#when-live-data-are-missing) is a separate check.

## Live at midnight

![At midnight there are two open connections. The last complete quarter-hour has a mean occupancy of 1.67. Neither input includes the arrival at 00:03.](figures/live-on-time.svg)

At 00:00 the live state already describes the start of the first interval. No projection is necessary. Two vehicles are connected. A was present for 15 minutes and B for 10 minutes in the previous quarter, so its observed mean was **(15 + 10) / 15 ≈ 1.67**.

The current count of 2 and the previous mean of 1.67 are inputs. Neither is the prediction for 00:15. No model can yet know that a third vehicle will arrive at 00:03.

## Live at 00:05

**In the preview, the 00:15 point combines observations with a forecast for the rest of the interval.** The worker starts five minutes after midnight. Two vehicles have stayed connected since midnight, a third joined at 00:03 and none has left. Assume the operator has confirmed all events through 00:05.

![The first five minutes contribute 12 vehicle-minutes and 0.60 kWh. The remaining ten contribute an estimated 30 vehicle-minutes and 2 kWh. The 00:15 point is 2.80 vehicles and 2.60 kWh.](figures/live-late.svg)

### Worked example

For a simple calculation, suppose the model returns a mean of **3 vehicles** and a total of **3 kWh** for a full 15-minute step. The service uses the model mean and average energy rate for the uncovered time. This is a proportional approximation using the existing model. No separate ten-minute model runs.

| Quantity | Measured from 00:00 to 00:05 | Estimated from 00:05 to 00:15 | Published at the 00:15 timestamp |
| --- | --- | --- | --- |
| Occupancy | 2 × 3 + 3 × 2 = 12 vehicle-minutes | 3 × 10 = 30 vehicle-minutes | (12 + 30) / 15 = **2.80 vehicles** |
| Energy | A delivered 0.50 kWh, B had finished charging and C delivered 0.10 kWh | 3 × 10/15 = 2.00 kWh | 0.60 + 2.00 = **2.60 kWh** |

Only the **first** point changes. The same observed contribution and time weights apply to each available quantile. Occupancy stays between zero and the configured capacity. The next 95 values keep their original timestamps and predictions.

### Which observations count?

- **Occupancy** uses the overlap of each session with the elapsed part of the interval, including vehicles that have already unplugged. With a configured freshness check, coverage ends at the last accepted completeness confirmation. With no freshness check the service assumes complete event delivery through the start of calculation. A confirmation at 00:03 for a 00:05 run gives three observed minutes. If coverage ends at or before midnight the full point comes from the model.
- **Energy** uses differences between timestamped cumulative kWh readings for the same connection. Vehicle A's counter went from 1.50 kWh at 00:00 to 2.00 kWh at 00:05. Vehicle B was already fully charged. Vehicle C plugged in at 00:03 with a zero baseline. A completed visit can use its final kWh at unplug. A power reading in kW alone cannot establish a measured energy total.
- **Incomplete meters** can shorten energy coverage independently. The worker uses the latest common time through which it can account for the entire site from the interval start. If every connection is covered only through 00:02 with 0.20 kWh, the energy result is 0.20 + 3 × 13/15 = **2.80 kWh**. Without a usable common period it keeps the full model energy. A confirmed empty site contributes a measured zero.
- **Model inputs** still differ. `sim`, `reg` and `reg_prob` see three current connections at 00:05. Timestral's model history ends at midnight with a mean of 1.67. Its first occupancy estimate also gets the observed five minutes after inference. Timestral has no energy output. `calendar_only` and a calendar fallback use no live observations.

### Verify the first point

The cockpit shows the observed durations under **On-demand forecast**. For the worked example, `forecast_context.first_interval` in the [POST result](api.md#generate-on-demand) or `GET /total_occupancy` contains the following site totals. `GET /total_energy` returns the adjusted energy value. Timestral omits the energy fields.

```json
{
  "observed_until": "2027-01-08T00:05:00+00:00",
  "observed_minutes": 5,
  "vehicle_minutes": 12,
  "energy_observed_until": "2027-01-08T00:05:00+00:00",
  "energy_observed_minutes": 5,
  "measured_energy_kwh": 0.6
}
```

With zero energy coverage, `measured_energy_kwh` and `energy_observed_until` are null. The whole `first_interval` object is absent for an early or on-time run, a calendar-only calculation, a historical replay or a live run with no confirmed time inside the interval. The live persistence limit applies only to **future** starts. A delayed scheduled run uses the same rules as a manual run.

For [backtesting](validation.md), keep the issue that was actually available by the decision time. The 00:05 update already includes information from inside the target interval and cannot stand in for a midnight prediction.

## API examples

Send one of the following bodies to `POST /forecaster/pilot/{pilot_id}/forecast`. The example dates illustrate the timing at execution. Replace them with the desired date and UTC offset.

| Worker starts | JSON body | First interval | Publication |
| --- | --- | --- | --- |
| 23:55 on 7 January | `{}` | 23:45–00:00 | Publishes the current curve |
| 23:55 on 7 January | `{"forecast_at":"2027-01-08T00:15:00Z"}` | 00:00–00:15 | Separate curve, five-minute gap |
| 00:00 on 8 January | `{"forecast_at":"2027-01-08T00:15:00Z"}` | 00:00–00:15 | Separate curve, zero gap |
| 00:05 on 8 January | `{"forecast_at":"2027-01-08T00:15:00Z"}` | 00:00–00:15 | Separate curve, interval in progress |
| 00:05 on 8 January | `{}` | 00:00–00:15 | Publishes the current curve |
| 00:05 on 8 January | `{"forecast_at":"2027-01-08T00:30:00Z"}` | 00:15–00:30 | Separate curve, ten-minute gap |

An explicit `forecast_at` requests a calculation now. It leaves the operational feed unchanged. An empty JSON object uses the current grid interval even when the timer has a lead. At or after the requested first timestamp, the service treats the request as historical. It requires an activated version and sets the observation cutoff to the interval start.

Check `forecast_context.input_mode`, `model` and `reason` for the effective data source. When the preview API projects live state, `forecast_context.persistence` reports the observation time, projected start, duration, connection count and energy from known power readings.

[Integration guide](integration.md) · [On-demand API](api.md#generate-on-demand) · [Automatic forecast times](training.md#automatic-forecast-times)
