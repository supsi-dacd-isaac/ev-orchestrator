# Backtest a saved version

A backtest replays complete forecasts from a **fixed** fitted version. Use representative weekdays, weekends and special dates with trustworthy observations. For each origin the service reconstructs inputs available from session times through that issue. Frozen mode uses only its fitted history. An open connection contributes to live occupancy while its eventual departure and total energy are unknown.

```json
{
  "version_id": "00000000-0000-4000-8000-000000000001",
  "start": "2025-04-01T00:00:00+02:00",
  "end": "2025-04-08T00:00:00+02:00",
  "stride_minutes": 1440
}
```

Substitute a ready training ID and send to `POST management/backtest`. End by the current time. The first issue and spacing must align with the UTC output grid. Only complete horizons are included, up to 384 issues and 40,000 forecast points. The stride accepts 15–10,080 minutes. Here there are seven midnight issues with 96 targets each. A fixed 1,440-minute stride can shift the local hour across daylight-saving transitions.

## Choosing the first issue

For an independent evaluation, start at or after the training cutoff. To inspect how well a saved model fits its own history, you can start earlier. The cockpit shows a warning and keeps **Run backtest** available. No additional confirmation or API parameter is required.

For example, if training ended on April 3 at midnight in the same time zone, the April 1 and 2 issues above precede the cutoff. All seven forecasts are scored together. The API returns HTTP 202 and saves `config.training_cutoff` in UTC, `config.issues_before_cutoff` (2 here) and `config.warning` with the operation. At or after the cutoff the count is zero and the warning is null. These fields remain available when you reopen the result or delete the fitted version.

Earlier issues can benefit from observations used during fitting, including data recorded after the simulated issue time. Accuracy can therefore look too good. Use a separate run starting at the cutoff to measure performance on unseen data. The service keeps the saved fit and reconstructs live inputs at each historical issue. Timestral uses its pretrained weights and needs enough preceding history for its context. Its warning refers to the preparation date. Operational forecasts retain their original time restrictions.

## Reading the results

Each series point includes occupancy (`forecast`, `actual`), predicted energy (`energy_kWh`) and an estimate from the session totals (`estimated_energy_kWh`). The two quantities cover the same preceding interval. For example, a completed visit delivering 8 kWh over two hours contributes 1 kWh to each full quarter-hour. This assumes uniform delivery while connected. It cannot recover the measured power profile. Intervals overlapping sessions still open at the observation cutoff have a null estimate. For `reg_prob`, `energy_quantiles` gives kWh by probability level.

Earlier backtests retain their original occupancy results. Rerun a backtest to record energy. Timestral has no energy prediction. Missing values are null. The published curve lookup also returns the energy fields, with estimates only for elapsed, end-labelled intervals. The history preview includes the same session estimate.

Poll `GET management/operations/{id}`. Read `summary.metrics.all`, `summary.by_step` and `summary.origins`. For curves request `GET management/operations/{id}/series/0` and increment the zero-based index. Compare candidates on identical grids, intervals and strides.

| Metric | Interpretation |
| --- | --- |
| n | Number of evaluated targets. Overlapping forecasts can score the same observed interval at different leads. |
| MAE | Mean absolute vehicle-count error. Lower is better. |
| RMSE | Square root of mean squared error. Large misses count more. |
| Bias | Mean forecast minus measured occupancy. Negative means underprediction. |
| Pinball | Mean quantile loss across the returned levels and targets. For strict comparisons use the same levels. Timestral and reg_prob supply different grids. |
| P10–90 coverage | Fraction of observations inside the inclusive central interval. Compare with 80% and inspect the interval width. Zero-heavy observations can inflate coverage. |
| Median inference seconds | Median elapsed time of a replay call, including data access. Excludes queue delay and fitting. |

Metrics concern **mean occupancy in each preceding interval**. The observed value is computed from exact overlaps with the sessions, including partial visits. Groups use target-local weekdays, weekends, public and school holidays, with separate lead-time ranges. Groups can overlap. `n=0` means there is no score. Inspect the first few hours and morning ramp, where a small daily MAE can conceal a timing error.

Historical replay infers data availability from event timestamps. It does not reproduce late deliveries, the historical feed watermark or automatic stale-mode transitions. A snapshot created later can support retrospective evaluation if the fit is truncated at the historical cutoff. It cannot demonstrate that the export was available then. Missing records can appear as zero presence. Confirm the observation window independently. Use archived published issues to evaluate operational behavior.
