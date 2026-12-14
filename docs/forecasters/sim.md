# Simulation forecaster (`sim`)

Use `sim` for a pilot-level trajectory built from individual arrivals, connection durations and energy. Choose [live station state](integration.md#live-connections) or [a frozen session export](integration.md#calendar-only). Either input mode works on demand and on a timer. Each run generates one simulated trajectory.

## Inputs and learned profiles

The worker builds the simulator from completed sessions for the pilot. It uses the charger identifier, connection start and end, connection duration in hours and total delivered kWh. Per-charger admission limits come from peak historical overlap of `[start, end)` intervals. A charger with no completed history can contribute a live connected vehicle through reconciliation, but has no learned arrival profile.

For each charger and local date, the simulator samples one historical day's full arrival profile. Profiles include quiet dates within the observed interval and use recency weights with a 90-day half-life. The default pools use the same weekday where there are at least eight comparable dates, otherwise the same weekday/weekend class. Daylight-saving status and configured calendar flags can refine the candidate pool. An explicit site closure suppresses new arrivals, while vehicles already connected can still depart.

Arrival bins are 15 minutes by default. Set `options.statistics_resolution_minutes` to 15, 30, 60 or 120. For coarser bins, the simulator assigns each arrival once to a quarter-hour within its bin. A repeated autumn clock slot uses a single wall-clock bin. An arrival draws a duration and energy together from actual session pairs, with broader pools available when charger and time-of-day data are sparse.

## Starting state and step logic

- **Live.** The worker counts connections by charger at actual run time. With `use_connection_ages` enabled, each active vehicle's elapsed connection time $a$ is used to sample a historical pair $(T,E)$ with $T>a$ and $E\leq PT$, where $P$ is the configured per-vehicle power. The sampled starting state has remaining time $T-a$ and remaining energy $\max(E-Pa,0)$. There is a tail fallback for connections that outlast the fitted pairs. With ages disabled the simulator seeds from observed counts and sampled pairs.
- **Calendar only.** A selected immutable pilot snapshot supplies the history. The simulator warms up before the forecast origin using earlier simulated arrivals for up to the longest feasible historical connection, rounded up to its warm-up step. This can carry occupancy across midnight. The run uses a seed derived from the pilot, snapshot and origin.

At each step of $\Delta$ hours it admits sampled arrivals while there are free places at the charger. It samples feasible pairs satisfying $E\leq PT$, reduces remaining energy by up to $P\Delta$ and reduces remaining time by $\Delta$. A vehicle leaves once both reach zero or below.

```mermaid
flowchart LR
    A["Completed sessions"] --> B["Charger arrival profiles and paired duration and energy"]
    B --> C["Seed from live state or warm up from the snapshot"]
    C --> D["Sample arrivals and enforce charger limits"]
    D --> E["Advance remaining time and energy"]
    E --> F["Publish pilot occupancy and kWh estimates"]
```

## Outputs and limits

The first timestamp ends the first simulated interval at `origin_time + sim_dt_hours`. The simulator sums each vehicle’s connected fraction of the preceding interval and the kWh delivered during it. It computes these values before advancing the state. For example, a vehicle that disconnects after six minutes contributes 0.4 to the quarter-hour average. The vehicle can stay connected with zero energy. Longer steps accumulate substeps of at most 15 minutes. The trajectory has `sim_steps` points.

The worker clips pilot occupancy to zero through the registered capacity or `options.capacity` override. That override sets the published ceiling. Internal admissions use historical charger limits. Capacity increases or changes in usage need representative history. Repeated runs can vary in live mode. The service publishes no quantiles or calibrated intervals for this model.

There is no fixed minimum number of weeks for `sim`. Build profiles from representative open and quiet days and check for positive finite durations and nonnegative finite energy values compatible with the configured power. An empty completed history skips training. Sparse profiles and infeasible pairs can make simulated admissions unrepresentative.

## Configuration example

For managed training, use [the recipe format](training.md) with `kind` set to `sim`, `freq` set to `15min` and `horizon` set to 96. For an unmanaged job, send the following payload to `PUT /db/forecast_jobs/{job_id}` to emit 96 quarter-hour values. The simulator uses the three top-level `sim_*` fields for its step count, step duration and per-vehicle power. See [pilot presence forecasts](../pilot-presence-forecasts.md) for session ingestion, snapshots, feed freshness and reading the outputs.

```json
{
  "kind": "sim",
  "timezone": "Europe/Brussels",
  "sim_steps": 96,
  "sim_dt_hours": 0.25,
  "sim_power_kw": 11,
  "options": {
    "input_mode": "live",
    "use_connection_ages": true,
    "statistics_resolution_minutes": 30
  }
}
```
