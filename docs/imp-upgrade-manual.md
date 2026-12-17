# Manual upgrade and recovery for IMP

Prefer the [single-command upgrade](imp-upgrade.md) for a standard installation. Follow this manual procedure if you manage the change yourself. If the script has already created a backup, see [failure and rollback](#5-failure-and-rollback) before taking any further action.

Use this procedure for an existing PostgreSQL 16 installation with Docker Compose v2 and the published GHCR image. Use the stable tag `v0.3.1` and the [matching Compose file](../docker-compose-deployment.yml). Schedule a maintenance window. Keep clients paused until the checks pass.

## What changes

- Keep the existing PostgreSQL database, Redis service, pilot data, policies, ports, project name, volumes and private `.env`. Preserve `AUTH_SECRET_KEY` and `EV_SECRETS_KEY` exactly. Replacing the latter prevents decryption of stored pilot credentials. No new application secret or host Python installation is required.
- Replace the old deployment template with the [file from the selected release](../docker-compose-deployment.yml), merging local overrides. Changing only the tag in the v0.2.3 file misses the training worker, queue routing, shared storage and startup order.
- The API automatically migrates the database before serving requests. No SQL files, database reset or pilot re-registration are required. The database role must own the affected tables and have CREATE access in the current schema `public`. For separate migration credentials see [custom service managers](forecasters/deployment.md#upgrade-checklist-for-the-installation-team).
- `REST_TIMEOUT_SECONDS` is optional. If absent, the external policy REST client uses 120 seconds per HTTP phase. An explicit value such as 60 still applies. Demand and generation forecasts run in parallel when both are required. Check client and proxy deadlines separately. This setting does not change the 30-second on-demand EV forecast wait.
- Timestral alone requires [separate CPU weights](forecasters/deployment.md#optional-cpu-checkpoints). No weights are needed for existing ANN policies, sim, reg or reg_prob.

## 1. Identify the running installation

For the standard deployment, run the [read-only preflight](imp-upgrade.md#automatic-upgrade) before stopping services even if you plan to upgrade manually. For custom deployments compare the installed schema with the running version and verify the migration role on a restored copy. The automatic SQL revisions start from v0.2.3. Do not replay older policy migrations.

Use Bash in the existing deployment directory. Use the same project name, overrides and Docker context for every command. Replace `docker-compose-deployment.yml` with the site's actual filename throughout this procedure, including the backup and restore steps. Adapt the function if the site already uses `-p` or additional `-f` files. Stop if the service list, image revision or mounted volumes do not match the installation you intend to upgrade. Check available disk space for both images and the backup.

```bash
set -euo pipefail
umask 077
evcompose() { docker compose --env-file .env -f docker-compose-deployment.yml "$@"; }
evcompose ps
api=$(evcompose ps -q orchestrator)
worker=$(evcompose ps -q celery_worker)
previous=$(docker inspect --format '{{.Image}}' "$api")
test "$previous" = "$(docker inspect --format '{{.Image}}' "$worker")"
docker image inspect "$previous" --format '{{json .RepoDigests}} {{index .Config.Labels "org.opencontainers.image.revision"}}'
docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}} {{range .Mounts}}{{.Name}} {{.Destination}} {{end}}' "$(evcompose ps -q db)" "$worker"
```

Record the actual image digest. The v0.2.3 deployment file uses `:latest`, which can now point to a newer image. Do not pull or recreate the application services with the old file. For rollback, use the saved digest. Always pin the approved version in the new file. Preserve the old image locally and retain registry access. Record enabled forecast jobs, pilot and charger counts and current policy assignments. Save custom override files and any separately managed models or weights alongside the backups. Restrict access to the backup directory and move a protected copy off host.

```bash
backup=$(mktemp -d "$HOME/ev-before-upgrade.XXXXXXXX")
cp -p .env docker-compose-deployment.yml "$backup/"
docker image inspect "$previous" --format '{{json .RepoDigests}}' > "$backup/images.json"
printf '%s\n' "$previous" > "$backup/image-id"
```

## 2. Pause writes and back up

Pause incoming events, integrations and scheduled callers. Stop the scheduler and API, then wait for in-flight work and queued jobs to drain. Include any custom workers. Keep PostgreSQL and Redis available. Never run `down -v` or prune volumes.

```bash
evcompose stop -t 120 celery_beat orchestrator
evcompose exec -T celery_worker celery -A app.celery_apps.worker.celery_app inspect active -t 5
evcompose exec -T celery_worker celery -A app.celery_apps.worker.celery_app inspect reserved -t 5
```

Once the worker reports no work and the queues are empty, continue in the same shell.

```bash
evcompose stop -t 120 celery_worker
evcompose exec -T db sh -c 'pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB"' > "$backup/database.dump"
evcompose exec -T db pg_restore --list < "$backup/database.dump" > "$backup/contents.txt"
docker run --rm --network none --volumes-from "$worker:ro" "$previous" \
  tar -czf - -C /app/app/services/ev_forecast/artifacts . > "$backup/artifacts.tgz"
tar -tzf "$backup/artifacts.tgz" > "$backup/artifacts.txt"
(cd "$backup" && sha256sum database.dump artifacts.tgz > SHA256SUMS && sha256sum -c SHA256SUMS)
```

Check that the archive contains the expected tables and files. Rehearse the restore on an isolated database with no external integrations before the production change. Archive listings alone do not prove recoverability.

## 3. Install the release

Put the chosen release's deployment file in the same directory. Reapply local network restrictions, proxy and storage overrides. Keep PostgreSQL and Redis private. Preserve the existing `pg_data` and `forecast_artifacts` mounts. Share the writable artifact volume with the API and both workers. In the existing `.env`, set **one** `EV_ORCHESTRATOR_TAG` entry to the approved tag. For this release use `EV_ORCHESTRATOR_TAG=v0.3.1`. Check for shell overrides.

```bash
evcompose config --quiet
evcompose config --images
evcompose pull orchestrator celery_worker forecast_training celery_beat
evcompose up -d --wait --wait-timeout 180 db redis orchestrator
evcompose exec -T orchestrator python -m app.db.migrate --check
```

Expect `EV schema revision 2 OK` for v0.3.1. Verify the original database and volume names, existing pilots, policy assignments and job settings before starting workers. An empty pilot list on an existing installation is a stop condition. Check the project and mounts before proceeding.

## 4. Verify and resume

```bash
evcompose up -d --wait --wait-timeout 180 celery_worker forecast_training
evcompose ps
curl -fsS http://127.0.0.1:8000/health
evcompose exec -T celery_worker celery -A app.celery_apps.worker.celery_app inspect active_queues -t 5
```

Use the site's API address if different. Expect HTTP 200 and `{"status":"OK"}`. Allow workers to finish booting and verify that one consumes `celery` and one consumes `forecast_training`. Log in using an existing account. Check `GET /db/pilots` and `GET /db/chargers`. For a pilot with a forecast job, check [management and published results](forecasters/api.md). Avoid sending synthetic charging events to a live pilot.

The upgrade preserves existing job settings and historical points. It does not retrain models during startup. A legacy job may refit on first use. Before resuming scheduled predictions, [train and validate](forecasters/training.md) models that used instantaneous occupancy or start-labelled energy. New timestamps mark the end of each interval. For a 15-minute point at 14:00, occupancy is the time-weighted mean and energy is the kWh delivered from 13:45 to 14:00. Validate on a test pilot first. Existing RL policy assignments are independent of forecast model training.

```bash
evcompose up -d --wait --wait-timeout 180 celery_beat
evcompose ps
```

Resume callers. Check the next expected event, policy response and scheduled forecast where enabled. Retain the backup through the observation period.

## 5. Failure and rollback

If the automatic upgrade stopped after migration started, set `backup` to the private backup directory printed by the script. Read `project.json` there to identify the original project and Compose files. Define `evcompose` as in step 1 with those same options. The backup contains the original settings, deployment files, previous image identifiers, database dump, artifacts and checksums. The original volumes remain in place. Check service status before deciding whether to repair startup or recover from the backup.

If startup fails, keep callers paused and workers stopped. Inspect `evcompose logs --tail 100 orchestrator db` locally and redact secrets before sharing. A failed migration transaction rolls back all its pending changes. A later failure can occur after commit. The API waits up to 30 seconds for a database lock. Check blocking writers, ownership, schema and image version before retrying. Do not edit migration history or run old SQL scripts. A restart skips recorded revisions and checks their hashes.

For application rollback, stop all new application services, preserve the current database and artifacts, and reconcile any writes received after the backup before switching back. There is no automatic downgrade. Restore to **new, empty** storage first. Never overwrite the running database or merge model directories.

```bash
evcompose stop -t 120 celery_beat forecast_training celery_worker orchestrator
(cd "$backup" && sha256sum -c SHA256SUMS)
# Set RESTORE_DB_CONTAINER and RESTORE_ARTIFACT_VOLUME to isolated recovery resources.
# Use PostgreSQL 16 with the original owner and an empty database already created.
docker exec -i "${RESTORE_DB_CONTAINER:?}" sh -c \
  'pg_restore --exit-on-error -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < "$backup/database.dump"
docker run --rm -i --network none -v "${RESTORE_ARTIFACT_VOLUME:?}:/restore" \
  "$(cat "$backup/image-id")" tar -xzf - -C /restore < "$backup/artifacts.tgz"
```

Restore the saved Compose file, overrides and private settings in the recovery environment. Pin every application service to its original image digest recorded in `images.json`. For v0.3.0 this includes the API, worker, training worker and scheduler. For v0.2.3 there are three application services. The v0.2.3 template ignores `EV_ORCHESTRATOR_TAG`. Point it at the recovered PostgreSQL and artifact volumes and an isolated broker. Verify health, authentication, row counts and policy assignments before routing clients back. Keep only one scheduler running. Do not replay charging events without reconciling them with the site operator.
