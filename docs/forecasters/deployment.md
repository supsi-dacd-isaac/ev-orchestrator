# Deployment handoff

## Build and distribution

The [publish workflow](../../.github/workflows/publish-docker.yml) runs on **release published**. It builds the CPU-capable runtime and publishes `ghcr.io/supsi-dacd-isaac/ev-orchestrator` with the exact release tag. Only stable releases also update `latest`. Pin a pre-release explicitly, for example with `EV_ORCHESTRATOR_TAG=v0.3.0-rc.2`. A branch push does not publish this image. The installation team chooses when to deploy the released version.

For an isolated development environment use the [development Compose file](../../docker-compose.yml) and `uv sync --locked`. For a CPU image with the optional Timestral runtime build with `docker build --build-arg INSTALL_TIMESTRAL=true -t ev-orchestrator:test .`. Checkpoints are separate from the application image.

## Upgrade checklist for the installation team

1. Record the previous tag, Compose configuration and enabled jobs. Back up the database, model volume and separately managed weights. Keep credentials outside version control.
2. Obtain the [deployment Compose file](../../docker-compose-deployment.yml) from the selected release and set `EV_ORCHESTRATOR_TAG` to the published tag. Keep the existing project name and volumes. Configure the host weights directory if applicable. Use the same app image for API, inference, training and scheduler.
3. Stage the image and review service definitions with `docker compose -f docker-compose-deployment.yml config --quiet`. During the upgrade window, drain any in-flight work and stop the app services. Keep PostgreSQL available.
4. On existing databases, apply [forecast inputs](../../app/db/migrations/add_forecast_inputs.sql) then [forecast management](../../app/db/migrations/add_forecast_management.sql) with a schema owner. Both migrations are additive and repeatable. Rerun the management migration even if versioned forecasting was already installed. It adds the nullable `next_retrain_at` deadline and initializes previously enabled retraining timers. The [fresh schema](../../app/db/db_schema.sql) includes both. A database predating the pilot forecast tables must have those earlier migrations applied first.
5. Start the API, `celery_worker` for `celery`, `forecast_training` for `forecast_training`, and `celery_beat` for scheduling. Mount the same persistent `FORECASTERS_ARTIFACTS_DIR` on the API and both forecast workers. The API needs write access for [version deletion](api.md#delete-an-inactive-version). Preserve the directory across restarts. Load only worker-produced artifacts from trusted storage. Keep shared Timestral weights outside this directory.
6. When upgrading from instantaneous presence or start-labelled energy, refit `sim`, `reg` and `reg_prob` with the existing sessions or snapshots. Prepare Timestral again and validate the new interval averages. Keep older results separate. Check for [interval-end metadata](api.md#reading-timestamps) on new curves before comparing with measurements.
7. Verify service health, existing jobs and an authenticated management read. On a test pilot with scheduling off, train and backtest, confirm no publication, activate and request a current curve. Check that a separate `forecast_at` request leaves the published curve unchanged. Verify the [live feed or frozen inputs](integration.md) and an enabled pilot's next scheduled issue.

Example for the deployment Compose file and an **existing** database using its configured database role, from a checkout of the chosen release.

```sh
set -eu
for file in add_forecast_inputs.sql add_forecast_management.sql
do
  docker compose -f docker-compose-deployment.yml exec -T db \
    sh -c 'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
    < "app/db/migrations/$file"
done
```

The application image also contains the SQL under `/app/app/db/migrations`. For application rollback, restore the previous app services and compatible settings and artifacts together. Select original job settings before reverting to a version without managed models. Keep backups available. A rollback to a previous **model** on the same application only needs [version activation](training.md).

## Optional CPU checkpoints

Prepare each selected model once, on a machine with download access and the optional runtime, then transfer the prepared directory to the application host.

```sh
uv run --locked --extra timestral python scripts/prepare_ev_timestral.py 123 --weights-dir ./forecast-weights
uv run --locked --extra timestral python scripts/prepare_ev_timestral.py 209 --weights-dir ./forecast-weights
```

The deployment Compose file mounts `EV_TIMESTRAL_HOST_DIR` read-only in both workers. The directory must contain the prepared size subdirectories. Limit CPU threads and benchmark on the target host. GPU hardware is unnecessary.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Queued work never starts | Training worker connected to the same broker and listening on `forecast_training`. Queued tasks expire after an hour. A scheduler check marks timed-out work failed, including running work without progress for a day. |
| Training ready, inference misses a model | Shared volume, artifact permissions, version agreement and both checkpoint mounts |
| Skipped issue | Last result, watermark age, snapshot availability and calendar availability |
| Wrong local hour | Pilot and model IANA zones, input offsets and whether the client requested `tz=UTC` |
| Empty or stale result | Enabled flag, RedBeat entry, inference worker and actual origin. Training and activation alone do not publish. |
| Incomplete comparison | Check the issue interval, frequency, horizon and stride. Inspect observation coverage. |

History snapshots and evaluation curves contain site data. Manage retention and backups as for session history. Display limits on the operation list do not remove stored data.
