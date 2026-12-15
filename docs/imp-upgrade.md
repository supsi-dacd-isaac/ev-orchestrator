# Upgrade EV Orchestrator at IMP

Choose the **automatic upgrade** below or follow the [manual procedure](imp-upgrade-manual.md). Both keep the existing pilots, sessions, credentials and policy assignments.

## Automatic upgrade

1. Save [upgrade.py](../scripts/upgrade.py) in the **running deployment directory** beside `.env` and `docker-compose-deployment.yml`. On GitHub use **Download raw file**. Leave both existing files in place.
2. During the maintenance window, pause external callers. Run the following command with the approved release tag. Check the project and data counts, then type `UPGRADE` once.

   ```bash
   python3 upgrade.py v0.3.0
   ```

   **Example only.** Use this tag only after the stable release is published and approved. For an isolated rehearsal with the current candidate use `python3 upgrade.py v0.3.0-rc.3 --allow-rc`. Add `--check` to inspect the installation without pulling an image, stopping services or writing files.
3. After the success message, sign in with your usual account, check the pilots and schedules, then resume callers. Keep a protected off-host copy of the printed backup directory.

## Before starting

Use the local Linux Docker host, Python 3.9 or newer and recent Docker Compose v2. No pip packages, Git checkout or SQL commands are required. Allow access to GitHub and GHCR. Reserve space for the new image, a backup and a temporary database restore. Keep your own backups of external weights and configuration files.

The script supports the standard v0.2.3 deployment and the matching template from RC3 onward. It discovers the running project and compatible Compose overrides in the same directory. Simple host port changes and a pinned v0.2.3 image are supported. For other edits, older schemas, external databases or custom service layouts use the [manual procedure](imp-upgrade-manual.md).

## What happens automatically

- The script checks the published release, configuration, volumes and image. It stops application writers and waits for pending work. PostgreSQL and Redis stay running.
- It saves the original files, image identifiers, database and forecast artifacts in a private `~/ev-before-upgrade.*` directory. It verifies checksums and restores the dump in an isolated temporary PostgreSQL container.
- It installs the matching Compose template, sets `EV_ORCHESTRATOR_TAG` in `.env`, starts the API and checks migrations and data counts before starting the workers and scheduler. It checks all three queues. Repeating the same command on the upgraded stack verifies the installation.
- Existing schedules are preserved. Legacy forecasting models can refit on first use. Review the [forecast changes](imp-upgrade-manual.md#4-verify-and-resume) before using scheduled predictions.

**If a check fails**, keep clients paused and read the message. A backup failure triggers a restart of the original services. Once migration starts, the script stops the application on failure and preserves the database and backup. Follow [recovery instructions](imp-upgrade-manual.md#5-failure-and-rollback) before resuming traffic.
