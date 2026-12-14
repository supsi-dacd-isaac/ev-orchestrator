# Timestral forecaster (`timestral`)

Use `timestral` for an occupancy-only probabilistic forecast from regularly sampled live history. The worker runs a pinned pretrained Timestral checkpoint on CPU. It does no site-specific training or residual calibration.

## Inputs and inference

1. Floor run time to the UTC quarter-hour and build a contiguous occupancy history through that anchor. At each grid timestamp, count sessions already started and subtract those already ended. The worker uses session times known at the run and needs no energy values.
2. Select `history_weeks` of 2, 4, 8 or 12 (default 12). The worker constructs exactly `672 × history_weeks` quarter-hour samples and checks that the first recorded pilot session is at or before the first sample. A site with insufficient recorded history skips the run. History alone cannot establish whether the feed was complete during silent periods.
3. With `timestral_calendar` enabled (the default), construct known covariates on the history and forecast grids. The base features are site-local hour, weekday, weekend, public holiday and daylight-saving status. Public holiday values need a configured country. If supplied, school coverage yields separate known-status and school-holiday indicators, and explicit site dates supply open and closed features.
4. Pass the occupancy sequence and optional aligned covariates to the checkpoint for 96 future steps. The adapter requires timezone-aware, continuously spaced input and finite numeric values. It validates the shape, finiteness and ordering of the returned quantiles.

## Outputs and limits

The output starts at the floored `origin_time + 15 minutes` and ends at `origin_time + 24 hours`. The grid is continuous in elapsed time across local clock changes. The adapter publishes 21 occupancy quantiles, from `0.01`, through `0.05` to `0.95` in increments of `0.05`, and `0.99`. It rounds the median for the point forecast, applies the actual live count as a floor on the first point and bounds the point and quantiles between zero and pilot capacity. Quantiles remain fractional and retain the checkpoint's uncertainty estimates after clipping. Check observed coverage on local data when using percentile bands. `total_energy` returns null.

The primary Timestral job supports live mode, a 15-minute frequency and 96 steps. A frozen export can run through an explicit `sim`, `reg` or `reg_prob` fallback if the live feed watermark is stale. This requires `max_live_age_minutes`, `on_stale: "calendar_only"`, `fallback_kind` and `snapshot_id`. That fallback is selected by watermark status. A missing checkpoint or insufficient lookback does not trigger it.

## Runtime and configuration example

Install the optional runtime with `uv sync --locked --extra timestral`, or build the image with `--build-arg INSTALL_TIMESTRAL=true`. Prepare the selected 123M or 209M parameter checkpoint with the repository's verification script.

```sh
python scripts/prepare_ev_timestral.py 123 --weights-dir /path/to/weights
```

Mount the prepared root read-only for the worker and point `EV_TIMESTRAL_WEIGHTS_DIR` to that root. The worker selects its `123` or `209` subdirectory and loads it locally. Size worker concurrency and CPU thread limits for the host.

This configuration uses eight weeks of recorded history and includes the Belgian public holiday calendar. See [pilot presence forecasts](../pilot-presence-forecasts.md) for feed freshness, calendar inputs and API reads.

```json
{
  "kind": "timestral",
  "freq": "15min",
  "horizon": 96,
  "timezone": "Europe/Brussels",
  "options": {
    "input_mode": "live",
    "timestral_size": 123,
    "history_weeks": 8,
    "timestral_calendar": true,
    "calendar": {"country": "BE", "version": "be-2026"}
  }
}
```
