# EV forecasting handbook

An operator can ask how many vehicles will be connected at a site every 15 minutes for the next day, without requesting charging actions. Each pilot has its own job. Use [on-demand generation](api.md#generate-on-demand), optionally combined with a schedule. A read returns the latest **published** series and never runs a model.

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
5. [Validate on unseen days](validation.md), compare versions, then deliberately activate the preferred candidate. Enabling the schedule is a separate step.
6. [Integrate using the HTTP API](api.md) or follow the [operator deployment notes](deployment.md).

## Four different time settings

| Setting | Example | Meaning |
| --- | --- | --- |
| `predict_periodicity_minutes` | 15 | How often the scheduler requests a new issue |
| `freq` × `horizon` | `15min` × 96 | Time between targets and number of targets |
| `options.statistics_resolution_minutes` | 60 | Pool historical observations in local hours, retaining 96 quarter-hour forecasts |
| `options.retrain_days` | 30 | Offer a fresh live candidate every 30 days for an enabled, versioned, locally fitted job |

If a job runs at 08:02 UTC with a 15-minute grid, its origin is 08:00 UTC. A managed version publishes 08:15 through 08:00 the following day. A daylight-saving transition can change the local wall-clock end time. New recipes derive simulator step count and duration from `horizon` and `freq`. Legacy simulator jobs without an explicit input mode preserve their original labels starting at the origin.

See also the [compact integration guide](../pilot-presence-forecasts.md) for direct configuration of unversioned jobs.
