# Probabilistic regression forecaster (`reg_prob`)

Use `reg_prob` for the [point regression](reg.md) and empirical occupancy quantiles around it. It uses the same two LightGBM point models, feature construction and forecast grid as `reg`. It supports live and calendar-only modes, and calibrates on historical predictions built with the chosen mode and settings.

The [operator's API calls](integration.md) are identical to those for `reg`. The service estimates quantiles from past prediction errors and requires no extra messages from the chargers.

## Calibrate on chronological predictions

1. Reserve a trailing part of the usable origins for calibration. The top-level `cal_fraction` defaults to 0.2. The split also keeps at least `horizon + 1` origins before calibration begins.
2. Divide the calibration origins into up to five consecutive blocks. For each block, fit on earlier origins with a full horizon of separation. When a session is open at the first issue in the block, energy training further excludes intervals that could use that session's final kWh. Calendar-only predictions in a block use the profiles available at its first issue. Live historical features use observations as they become available at each issue.
3. Collect the signed errors $r_{o,h}=y_{o+h\Delta}-\widehat y^{\mathrm{held\ out}}_{o,h}$. For occupancy and energy separately, estimate the residual quantiles for each local **origin hour** and lead. If an hour is absent, use the pooled residuals across hours for that lead.
4. Refit the two point models on all usable history. At emission, add each calibrated residual quantile to the raw point prediction for its origin hour and lead.

$$
\widehat Q_q(o,h)=\widehat y(o,h)+\operatorname{quantile}_q\{r_{a,h}\mid\operatorname{hour}_{\mathrm{local}}(a)=\operatorname{hour}_{\mathrm{local}}(o)\}.
$$

The eleven levels are `0.01`, `0.1`, `0.2`, `0.3`, `0.4`, `0.5`, `0.6`, `0.7`, `0.8`, `0.9` and `0.99`. The point forecast can differ from the reported median because the residual median can shift the band and occupancy point post-processing is separate.

## Outputs and requirements

- Each forecast timestamp ends a step. Occupancy point values and quantiles use the preceding interval mean. They remain fractional and are clipped to zero through pilot capacity. Energy labels and calibration residuals use kWh in that same interval.
- `total_occupancy` exposes the occupancy quantile map. The worker also stores nonnegative energy quantiles. The current `total_energy` endpoint returns the point kWh forecast only.
- Each range is marginal to one lead. For example, `0.1` to `0.9` is a nominal 80% interval for one time step. Coverage can vary with lead, local hour, clipping and shifts in usage. Check realized coverage on a later period before using the bands for decisions.
- Beyond the point model's training needs, sufficient usable origins must remain for chronological calibration and earlier fits. If no calibration block has usable training labels, training is skipped. Sparse hours can yield unstable quantiles even when fitting succeeds. A longer representative record helps estimate the tails.

## Configuration example

This calendar-only job uses an immutable export for both fitting and calibration. Replace the example UUID with the pilot snapshot UUID returned by the snapshot API. See [pilot presence forecasts](../pilot-presence-forecasts.md) for export availability and job configuration. To change `cal_fraction`, use the admin job configuration and set it strictly between zero and one.

```json
{
  "kind": "reg_prob",
  "freq": "15min",
  "horizon": 96,
  "timezone": "Europe/Brussels",
  "options": {
    "input_mode": "calendar_only",
    "snapshot_id": "00000000-0000-4000-8000-000000000001",
    "calendar": {"country": "BE", "version": "be-2026"}
  }
}
```
