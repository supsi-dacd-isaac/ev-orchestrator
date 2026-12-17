# Deployment handoff

## Build and distribution

The [publish workflow](../../.github/workflows/publish-docker.yml) runs on **release published**. It builds the CPU-capable runtime and publishes `ghcr.io/supsi-dacd-isaac/ev-orchestrator` with the exact release tag. A separate [manual workflow](../../.github/workflows/promote-docker-latest.yml) can point `:latest` at the verified image of the latest stable GitHub release. The deployment file requires `EV_ORCHESTRATOR_TAG` in the environment. For an existing installation, [upgrade.py latest](../imp-upgrade.md#choosing-a-release) resolves the stable GitHub release and pins its exact version. For a fresh v0.3.1 deployment, set `EV_ORCHESTRATOR_TAG=v0.3.1`. A branch push does not publish this image. The installation team chooses when to deploy the released version.

For an isolated development environment use the [development Compose file](../../docker-compose.yml) and `uv sync --locked`. For a CPU image with the optional Timestral runtime build with `docker build --build-arg INSTALL_TIMESTRAL=true -t ev-orchestrator:test .`. Checkpoints are separate from the application image.

## Upgrade checklist for the installation team

Follow the [IMP upgrade and rollback guide](../imp-upgrade.md) for commands, backups and acceptance checks. Start from an empty database, the v0.2.3 schema or a compatible earlier candidate of this release. Check older deployments separately before upgrading.

The API runs the [migration plan](../../app/db/migrate.py) at startup. Do not run individual SQL files. A transaction lock serializes concurrent starts. PostgreSQL commits the pending revisions and their checksums together. The API checks the schema even on subsequent starts. Unknown or modified revisions and incomplete databases stop startup. The [deployment Compose file](../../docker-compose-deployment.yml) waits for database readiness and API health before starting inference, training and scheduling.

For custom service managers, drain all writers first. Start the API and wait for `/health` before starting workers. If migration privileges are separate, run `python -m app.db.migrate` once with a schema owner in the selected image against the same database, then start the API with its usual role. Grant that role access to the new tables and read access to `public.ev_schema_migrations`. The command `python -m app.db.migrate --check` only verifies the schema.

- Mount the same persistent `FORECASTERS_ARTIFACTS_DIR` on the API and both forecast workers. The API needs write access for [version deletion](api.md#delete-an-inactive-version). Load only trusted worker artifacts. Keep shared Timestral weights separate.
- Refit `sim`, `reg` and `reg_prob` trained on instantaneous presence or start-labelled energy. Prepare Timestral again if used. Check [interval-end metadata](api.md#reading-timestamps) on new curves before comparing with measurements. A [model change](training.md) on the same application does not require a database rollback.
- On a test pilot with scheduling off, train, backtest, activate and request a current curve. Check that a separate `forecast_at` request leaves the published curve unchanged. Verify the [live feed or frozen inputs](integration.md) and an enabled pilot's next scheduled issue.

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
