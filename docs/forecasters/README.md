# EV forecasting handbook

An operator can ask how many vehicles will be connected at a site every 15 minutes for the next day, without requesting charging actions. Each pilot has its own job. Use [on-demand generation](api.md#generate-on-demand), optionally combined with a schedule. A read returns the latest **published** series and never runs a model.

## When does the forecast start?

The [illustrated timing guide](timing.md) follows one site across midnight. Compare [calendar only](timing.md#calendar-only), [early live projection](timing.md#live-at-2355), [a run at midnight](timing.md#live-at-midnight) and [a run five minutes late](timing.md#live-at-0005). Early live projection requires the preview API.

![The same 00:15 point covers 00:00–00:15 whether the calculation starts at 23:55, 00:00 or 00:05.](figures/forecast-clock.svg)

## Which calls does the charging operator make?

| Available data | Select under **Model → Data source** | Required after setup |
| --- | --- | --- |
| Historical CSV only | [Calendar only](integration.md#calendar-only) | No calls between exports. The service uses a frozen snapshot. |
| Plug-in and unplug events | [Live connections](integration.md#live-connections) | Record one session per visit. With freshness checks, send one [completeness confirmation](integration.md#confirm-feed-completeness) per pilot at the agreed cadence. |
| Live events plus a backup file | [Live with fallback](integration.md#when-live-data-are-missing) | Same live messages. Supply a snapshot for the backup model. |

Use the [integration guide with curl examples](integration.md) for the full sequence. Either source supports on-demand and scheduled forecasts. The timer generates predictions independently of how often the operator sends data.

## Interpreting a forecast point

Each timestamp marks the **end** of an interval. The point labelled 14:00 on a quarter-hour grid covers 13:45 up to 14:00. Occupancy is the sum of connected vehicle-minutes divided by 15. A vehicle present for the full interval and another present for six minutes give 1.4 vehicles. Energy is the kWh delivered in that same interval. A 2 kWh delivery is reported as 2 kWh. No power column is emitted. Timestral provides only occupancy. Other output frequencies use their own step duration.

The first point ends one step after the origin. A 96-point curve starting at 14:00 therefore describes 24 hours from 13:45 through 13:45 the following day in the absence of a clock change. Intervals have constant elapsed duration across changes of UTC offset. Live counts at the issue time can still be inputs. A vehicle can disconnect during the next interval, so that count is not a lower bound on the interval average.

**An interval already in progress (preview).** A live run at 00:05 combines observed vehicle-minutes and available meter deltas with estimates for the uncovered time. The first point still ends at 00:15. [See the calculation for occupancy, energy and quantiles](timing.md#live-at-0005).

**Upgrade note.** Refit earlier SIM, regression and probabilistic regression versions before use. Their saved targets are incompatible with these intervals. Prepare Timestral again and repeat evaluation with the interval-based context. Existing sessions and snapshots can be reused. Older benchmark results and published rows describe different targets and should be kept separate.

## Choose a pilot model

| Model | Best first experiment | Live inputs | Frozen history | Pilot output |
| --- | --- | --- | --- | --- |
| [sim](sim.md) | Explain arrivals, dwell times and charger limits | Current counts per charger, optional elapsed times | Yes, simulated warm-up | One sampled occupancy and energy trajectory |
| [reg](reg.md) | Minimize point error with a lightweight fit | Recent occupancy and completed-session energy, optional age groups | Yes, a separate calendar model | Occupancy and estimated energy |
| [reg_prob](reg_prob.md) | Quantify uncertainty around the same regression | Same as reg | Yes | Same point fit as reg for matching inputs plus 11 quantiles |
| [timestral](timestral.md) | Compare with a pretrained CPU model | Regular occupancy history over 2, 4, 8 or 12 weeks | Only as a separate local fallback | Occupancy and 21 quantiles, no energy |

For a new site, compare `reg` against `sim` on the same held-out days. Choose `reg_prob` when you need intervals. Use the actual plug capacity and local time zone. Site data determine whether calendar features or wider historical slots help. None of the model choices requires a change of charging policy.

## Start here

1. [Understand the pipeline](architecture.md) and the difference between per-charger forecasts, pilot forecasts and external signals.
2. [Prepare the session history](historical-data.md). Choose continuous event updates or a periodic file. Confirm that the pilot has one job. For a new site, **Forecast job → Guided setup** can register chargers from the file after review.
3. [Configure local holidays and exceptions](calendar.md). School calendars need an explicit coverage period.
4. [Train and manage versions](training.md). Run the [Python example](examples/candidate.py) against a test pilot. It stops after evaluation.
5. [Validate on unseen days](validation.md), compare versions and activate the preferred candidate. At the last step, keep automatic generation off or choose an issue interval. Activation alone does not publish a curve.
6. [Integrate using the HTTP API](api.md) or follow the [operator deployment notes](deployment.md).

## Forecast time settings

| Setting | Example | Meaning |
| --- | --- | --- |
| `predict_periodicity_minutes` | 15 | How often the scheduler requests a new issue |
| `schedule.issue_lead_minutes` | 5 | Dispatch 5 minutes before the first interval starts |
| `schedule.live_persistence_minutes` | 15 | [Project live connections](integration.md#what-happens-during-the-gap) for up to 15 minutes on scheduled and manual runs |
| `freq` × `horizon` | `15min` × 96 | Time between targets and number of targets |
| `options.statistics_resolution_minutes` | 60 | Pool historical observations in local hours, retaining 96 quarter-hour forecasts |
| `schedule.retrain_days` | 30 | [Prepare a candidate](training.md#automatic-retraining) every 30 days independently of forecast generation |

For a current request at 08:02 UTC on a 15-minute grid, the origin is 08:00 UTC. With 96 steps the first timestamp is 08:15 UTC and the last is 08:00 UTC the following day. A daylight-saving transition can change the local wall-clock end time. New recipes derive simulator step count and duration from `horizon` and `freq`. Direct simulator jobs use `sim_steps` and `sim_dt_hours`. All new curves label the interval end.

See also the [compact integration guide](../pilot-presence-forecasts.md) for direct configuration of unversioned jobs.
