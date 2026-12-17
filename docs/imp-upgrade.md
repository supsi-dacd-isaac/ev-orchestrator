# Upgrade EV Orchestrator at IMP

Choose the **automatic upgrade** below or follow the [manual procedure](imp-upgrade-manual.md). Both keep the existing pilots, sessions, credentials and policy assignments.

When upgrading from v0.3.0 to v0.3.1, the database schema and Compose services stay the same. The first scheduler refresh converts existing 15-minute forecast timers to [quarter-hour schedules](forecasters/training.md#automatic-forecast-times). Check the next scheduled issues after the upgrade. No model retraining or schedule edits are required.

### Testing v0.3.2-rc.1 in isolation

Keep production on the stable release. For an isolated rehearsal starting from v0.3.0, use the candidate's `upgrade.py` and run `python3 upgrade.py v0.3.2-rc.1 --allow-rc --check`. After the checks pass, repeat without `--check` and follow the backup and verification steps below. The candidate keeps the v0.3.0 schema and model files. Existing timers use zero lead and a 15-minute live persistence limit. Check the [dispatch times and deadlines](forecasters/training.md#when-a-scheduled-forecast-expires) and verify both workers. To rehearse [rollback](imp-upgrade-manual.md#5-failure-and-rollback), restore the pre-upgrade backup into an isolated environment with the original images and a fresh broker.

## Automatic upgrade

1. Download [the current upgrade.py](https://github.com/supsi-dacd-isaac/ev-orchestrator/blob/main/scripts/upgrade.py) to the Docker host using **Download raw file**. Run it on the host from the folder where you saved it. Leave the running containers, Compose files and `.env` in place. No Git clone or Docker pull is needed.

   **If you previously downloaded the v0.3.0 release attachment**, download the updated script before retrying. The original attachment expects a specific filename and working directory. The `latest` argument selects the application release and does not update the script.
2. Before scheduling downtime, check the installed version and the latest stable GitHub release.

   ```bash
   python3 upgrade.py latest --check
   ```

   Verify the printed project, directory and ordered list of Compose files. If an upgrade is available, the script checks compatibility without pulling an image, changing files or stopping services. Resolve any reported differences first. If the installed version matches the stable release, no upgrade is needed.
3. During the maintenance window, pause external callers and run the upgrade.

   ```bash
   python3 upgrade.py latest
   ```

   Verify the displayed project, installed version, target version and data counts. Type `UPGRADE` once to proceed. Any other response cancels the upgrade.
4. After the success message, sign in with your usual account, check the pilots and schedules, then resume callers. Keep a protected off-host copy of the printed backup directory.

### How the script locates an installation

The script reads the project name, working directory and ordered configuration files from the Docker Compose labels on the EV Orchestrator service. It uses the first file as the deployment template and keeps its original name. For example, `docker-compose.yml`, `compose.yaml` and `docker-compose-deployment.yml` all work. The script checks each service against the same configuration and preserves any compatible overrides.

If there is more than one project, the script first looks for a unique installation in the current directory. If the choice is still ambiguous it lists the project names and stops. To select a project, use the exact name reported by Docker in **both** commands. For a project named `imp`, first run the check and then use the approved release during the maintenance window.

```bash
python3 upgrade.py v0.3.1 --project imp --check
python3 upgrade.py v0.3.1 --project imp
```

If no project is found, check `docker compose ls -a` on the original Docker host using the same Docker context and account as the deployment. If the reported files are missing or the service is stopped, verify the original installation before proceeding. Do not rename files or restart services just to pass the check. When asking for help, share only the preflight output with sensitive paths redacted. Keep `.env` and credentials private.

### Choosing a release

`latest` looks up the release marked **Latest** on GitHub once per invocation. It excludes drafts and pre-releases, even with `--allow-rc`. The script uses that exact version for the Compose file and image and saves it in `EV_ORCHESTRATOR_TAG` in `.env` on upgrade. The Docker tag `:latest` can move independently. The script always uses the exact release tag. If your v0.2.3 Compose file still uses `:latest`, leave the stack running and let the upgrade script handle the image and Compose changes together. The script refuses downgrades and stops if GitHub cannot confirm the release.

The stable version can change between the check and the maintenance window. To install exactly what you reviewed, use the version printed by the check, for example `python3 upgrade.py v0.3.1`. If the script reports a different deployment template, download the matching script from the selected release and repeat the check.

To check the v0.3.1 upgrade specifically, run `python3 upgrade.py v0.3.1 --check`. Reserve `--allow-rc` for isolated pre-release tests.

## Before starting

Use the local Linux Docker host, Python 3.9 or newer and recent Docker Compose v2. No pip packages, Git checkout or SQL commands are required. Allow access to GitHub and GHCR. Reserve space for the new image, a backup and a temporary database restore. Keep your own backups of external weights and configuration files.

The script supports the standard v0.2.3 deployment and the matching template from RC3 onward. The original YAML files and `.env` must be regular files in the Compose project directory. Run with the local Docker context, using the original service names and GHCR image. Simple host port changes and a pinned v0.2.3 image are supported. For other edits, older schemas, external databases or custom service layouts use the [manual procedure](imp-upgrade-manual.md).

## Schema checks before downtime

The script reads PostgreSQL metadata in a read-only transaction using the running API and its database role. It compares all mapped tables, column types, nullability and required primary, unique and foreign keys with the installed version. On v0.2.3 it checks the permissions needed for the two forecast tables and schema creation, and rejects partial forecast migrations. On RC3 and newer it also verifies migration history. The check runs again immediately before stopping writers.

The September migrations allowed a nullable `actions.correction_applied` and used `text` for `system_errors.error_message`. Both layouts are supported. Leave existing rows and policy assignments intact. If another difference is reported, review the installation and rehearse recovery on a copy. Avoid running historical SQL files by hand.

## What happens automatically

- The script checks the published release, configuration, volumes and image. It stops application writers and waits for pending work. PostgreSQL and Redis stay running.
- It saves the original files, image identifiers, database and forecast artifacts in a private `~/ev-before-upgrade.*` directory. It verifies checksums and restores the dump in an isolated temporary PostgreSQL container.
- It installs the matching Compose template, sets `EV_ORCHESTRATOR_TAG` in `.env`, starts the API and checks migrations and data counts before starting the workers and scheduler. It checks all three queues. Repeating the same command on the upgraded stack verifies the installation.
- Existing schedules are preserved. Legacy forecasting models can refit on first use. Review the [forecast changes](imp-upgrade-manual.md#4-verify-and-resume) before using scheduled predictions.

**If a check fails**, keep clients paused and read the message. A backup failure triggers a restart of the original services. Once migration starts, the script stops the application on failure and preserves the database and backup. Follow [recovery instructions](imp-upgrade-manual.md#5-failure-and-rollback) before resuming traffic.
