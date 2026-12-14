# What runs where

## Pilot forecasting

See the [integration walkthrough](integration.md) for the API calls at each stage.

```mermaid
flowchart TD
    S[CSV import of completed visits] --> H[Session history]
    L[Live session creation and closure] --> H
    H -->|Completed sessions| T[Training queue]
    H -->|Freeze through cutoff| F[(Pilot snapshot)]
    F --> T
    C[Local calendar and model settings] --> T
    T --> V[Ready candidate or prepared checkpoint]
    V --> B[Historical replay]
    H -->|Observed occupancy| B
    B --> E[Evaluation metrics and curves]
    V -->|Operator confirms| A[(Active version)]
    A --> I[Inference worker]
    R[Optional timer] --> I
    O[POST forecast] --> I
    W[POST forecast_feed] -->|Completeness timestamp| I
    H -->|Live input only| I
    F -->|Calendar only or fallback| I
    I -->|Timer or current request| P[(Published pilot series)]
    I -->|Requested first timestamp| D[(Separate curve)]
    D --> Q[GET forecast by request ID]
    P -->|On-demand issues| Q
    P --> G[GET total_occupancy and total_energy]
    E --> X[Cockpit Explorer]
    P --> X
```

The scheduler synchronizes enabled jobs with RedBeat. It sends inference to the `celery` queue. The dedicated `forecast_training` queue handles candidate preparation and evaluation. Both workers share model storage. A management operation stores its settings, timestamps, result and optional compressed evaluation series in PostgreSQL. Each local fit uses a separate version directory. A prepared Timestral version references a local checkpoint.

Training, backtests and publication are independent. A replay never writes to the published series. Switching a version preserves the timer unless the activation request includes a schedule. A scheduled worker rechecks the active version and enabled flag before publication. A manual request checks the version independently of the timer. Consumers can still see a previous issue until a new one succeeds. Check the origin and context before using the values.

## Three distinct forecast families

| Scope | Inputs and result | How to inspect |
| --- | --- | --- |
| Individual connection | Completed sessions update local connection-hour energy and duration statistics and the duration distribution. A fresh charger can use shared generic statistics. These support estimates attached to charging sessions. | `GET /forecaster/charger/{charger_id}/latest` and `GET /forecaster/charger/{charger_id}/history` |
| Pilot | The four models in the [handbook](README.md) estimate connected vehicles and, where supported, energy on a regular grid. | `GET /forecaster/pilot/{pilot_id}/total_occupancy` and `total_energy` |
| Site demand and generation | A policy can request external demand and generation signals. These have their own providers and configuration. | [Signal configuration](../../README.md) and the action's decision context |

Changing a pilot model does not replace the per-charger hourly estimator, alter a policy or select a provider for demand and PV. The bulk history importer populates sessions for pilot forecasting. It does not replay control events or rebuild the per-charger statistics.
