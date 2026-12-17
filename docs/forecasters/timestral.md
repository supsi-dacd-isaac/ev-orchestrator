# Timestral forecaster (`timestral`)

Use `timestral` for an occupancy-only probabilistic forecast from regularly sampled live history. The worker runs a pinned pretrained Timestral checkpoint on CPU. It does no site-specific training or residual calibration.

## Inputs and inference

1. Floor run time to the UTC quarter-hour. For every timestamp up to that anchor, divide total connected vehicle-minutes over the previous 15 minutes by 15. The context is a continuous sequence of occupancy averages. It needs no energy values.
2. Select `history_weeks` of 2, 4, 8 or 12 (default 12). The worker constructs exactly `672 × history_weeks` quarter-hour samples and checks that the first recorded pilot session is at or before the first sample. A site with insufficient recorded history skips the run. History alone cannot establish whether the feed was complete during silent periods.
3. With `timestral_calendar` enabled (the default), construct known covariates on the history and forecast grids. The base features are site-local hour, weekday, weekend, public holiday and daylight-saving status. Public holiday values need a configured country. If supplied, school coverage yields separate known-status and school-holiday indicators, and explicit site dates supply open and closed features.
4. Pass the occupancy sequence and optional aligned covariates to the checkpoint for 96 future steps. The adapter requires timezone-aware, continuously spaced input and finite numeric values. It validates the shape, finiteness and ordering of the returned quantiles.

## Outputs and limits

The output starts at the floored `origin_time + 15 minutes` and ends at `origin_time + 24 hours`. The grid is continuous in elapsed time across local clock changes. The adapter publishes 21 occupancy quantiles, from `0.01`, through `0.05` to `0.95` in increments of `0.05`, and `0.99`. The point forecast is the fractional median of the previous quarter-hour’s average occupancy at each output timestamp. The point and quantiles are bounded between zero and pilot capacity. Quantiles remain fractional and retain the checkpoint's uncertainty estimates after clipping. Check observed coverage on local data when using percentile bands. `total_energy` returns null.

The primary Timestral job supports live mode, a 15-minute frequency and 96 steps. The operator sends [connection events and completeness confirmations](integration.md#live-connections). The service reconstructs the regular series. A frozen export can run through an explicit `sim`, `reg` or `reg_prob` fallback if the watermark is missing or stale, or the first interval starts beyond the live persistence limit. Within the limit, the service [extends occupancy history](integration.md#what-happens-during-the-gap) using the current connections. This requires `max_live_age_minutes`, `on_stale: "calendar_only"`, `fallback_kind` and `snapshot_id`. A missing checkpoint or insufficient lookback does not trigger it.

For a live interval already in progress, the preview adjusts the first occupancy estimate and all its quantiles using observed vehicle-minutes **after inference**. The model history still ends at the last completed grid boundary. Energy remains unavailable. See [the 00:05 example](timing.md#live-at-0005).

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
