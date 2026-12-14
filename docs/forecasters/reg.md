# Point regression forecaster (`reg`)

Use `reg` for pilot-level point forecasts of connected vehicles and interval energy. The worker fits two LightGBM regressors, one per quantity. Each regressor is shared across all lead times and takes the lead as a feature.

Follow the [operator integration guide](integration.md) to send connection and disconnection times in live mode or freeze an export to run without a live feed.

## Targets and input features

The training data are completed charging sessions with a connection start, connection end and final delivered energy. At timestamp t with step Δ, the occupancy label is the sum of the connection durations overlapping [t − Δ, t), divided by Δ. The energy label sums the shares of each session’s kWh overlapping the same interval, assuming uniform delivery over that connection. Interval kWh from session totals are an approximation when meter readings are unavailable.

| Mode | Features available at emission |
| --- | --- |
| `live` | Origin clock and calendar, actual connected count, recent grid occupancy and completed-session energy, their lags and rolling means and standard deviations, and recent occupancy at comparable local times. With `use_connection_ages`, the model also uses active counts aged under one hour, one to under four hours and at least four hours. |
| `calendar_only` | Origin clock and calendar and the frozen snapshot's historical mean occupancy at the target weekday and local slot. Current state and recent live observations are absent. |

In live mode, energy features use final kWh only from sessions already ended. An open connection contributes to occupancy and can contribute an age. Its eventual departure and kWh remain unknown. The historical comparisons use the same target local time on the preceding day and week, plus means and medians over up to 5 and 20 earlier weekdays. Lookups are censored at each model origin.

Both modes include the lead and the target's local hour, weekday and weekend indicator. Live historical comparisons also include target daylight-saving status. A configured site calendar supplies public holiday, school holiday and explicit site opening and closure indicators. These indicators are model features and a closure has no hard zero constraint.

## Fit and forecast

For each historical origin $o$ and a sampled lead $h \in \{1,\ldots,H\}$, the two models learn from the feature vector for $(o,h)$ and the separate targets at $o+h\Delta$. The fit keeps all usable origins and subsamples leads when the Cartesian product is large. Origin weights fall with age using a 90-day half-life. At emission the worker evaluates every lead directly from the same origin.

Historical profile widths of 15, 30, 60 and 120 minutes are supported through `options.statistics_resolution_minutes`. When the profile width exceeds the grid step, live historical comparisons average observations within each local slot and exclude incomplete slots at the issue. In calendar-only mode the width controls the frozen weekday/slot profile. The width leaves the target grid and the live lags unchanged. Changing it invalidates the saved model.

## Outputs and requirements

The origin is the run time floored to the configured grid. The first target is `origin_time + freq` and the last is `origin_time + horizon × freq`. If `horizon` is omitted the regression uses the integer number of steps in 24 hours. The worker preserves fractional occupancy and clips it to zero through pilot capacity. Current connected counts remain live inputs. Lagged occupancy and historical profiles use interval means. Energy is published in kWh per target interval and is clipped at zero. The occupancy API returns a null quantile map. For empirical prediction intervals see [probabilistic regression](reg_prob.md).

Training needs enough usable grid rows for the selected lag and rolling features and at least one origin with a complete target horizon. There is no universal minimum history duration. A live job also needs reliable recent session data to represent current occupancy. A calendar-only job can operate while the live feed is absent and depends on the selected export for scale and historical patterns.

## Configuration example

This pilot job emits one day of quarter-hour point forecasts, with hourly historical profiles and age counts enabled. See [pilot presence forecasts](../pilot-presence-forecasts.md) for job configuration, input feeds and output reads.

```json
{
  "kind": "reg",
  "freq": "15min",
  "horizon": 96,
  "timezone": "Europe/Brussels",
  "options": {
    "input_mode": "live",
    "use_connection_ages": true,
    "statistics_resolution_minutes": 60
  }
}
```
