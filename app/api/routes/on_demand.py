"""Authenticated generation and exact-result lookup for one pilot."""

import asyncio
from datetime import datetime
from time import monotonic
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from app.db.session import SessionLocal
from app.models import EvPilotForecastTimeseries as Point
from app.models import ForecastOperation
from app.services.common.auth import TokenData, get_current_user
from app.services.common.authorization import ensure_pilot_access
from app.services.common.db_utils import to_response_tz
from app.services.ev_forecast import on_demand as service

router = APIRouter()


class IssueOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_active: UUID | None = None
    forecast_at: AwareDatetime | None = None
    wait_seconds: float = Field(30, ge=0, le=30)


class ForecastPoint(BaseModel):
    timestamp: datetime
    occupancy: float
    energy_kWh: float | None
    quantiles: dict[str, float] | None
    energy_quantiles: dict[str, float] | None


class Pending(BaseModel):
    status: Literal["queued", "running"]
    request_id: UUID
    pilot_id: UUID


class Issued(BaseModel):
    status: Literal["ready"] = "ready"
    request_id: UUID
    pilot_id: UUID
    run_at: datetime
    origin_time: datetime
    forecast_context: dict
    points: list[ForecastPoint]


def _request(pilot_id, user, options):
    with SessionLocal() as db:
        ensure_pilot_access(db, user, pilot_id)
        try:
            kwargs = (
                options.model_dump(
                    exclude_unset=True, include={"expected_active", "forecast_at"}
                )
                if options
                else {}
            )
            return service.request_issue(db, pilot_id, **kwargs)
        except service.InvalidTarget as exc:
            raise HTTPException(422, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc


def _read(pilot_id, request_id, user):
    with SessionLocal() as db:
        pilot = ensure_pilot_access(db, user, pilot_id)
        run = db.scalar(
            select(ForecastOperation).filter_by(
                id_pilot=pilot_id, id=request_id, kind="forecast"
            )
        )
        if run is None:
            raise HTTPException(404, "Forecast request not found")
        if (
            run.status in service.PENDING
            and service.now() - run.created_at >= service.TIMEOUT
        ):
            service.expire(db, pilot_id)
            db.commit()
        if run.status in service.PENDING:
            return Pending(status=run.status, request_id=run.id, pilot_id=pilot_id)
        if run.status != "ready":
            reason = run.summary.get("error", "inference_failed")
            unavailable = reason.startswith("inference_") or reason in {
                "active_version_unavailable",
                "train_failed",
            }
            raise HTTPException(503 if unavailable else 409, reason)
        at = datetime.fromisoformat(run.summary["run_at"])
        if run.config.get("forecast_at"):
            rows = service.decode_curve(run.data) if run.data else []
        else:
            rows = db.scalars(
                select(Point)
                .filter_by(id_pilot=pilot_id, run_at=at)
                .order_by(Point.forecast_time)
            ).all()
        if (
            not rows
            or len(rows) != run.summary["rows"]
            or any(
                (r.forecast_context or {}).get("request_id") != str(request_id)
                for r in rows
            )
        ):
            raise HTTPException(
                410, "Requested forecast points are no longer available"
            )
        zone = pilot.timezone_name
        return Issued(
            request_id=run.id,
            pilot_id=pilot_id,
            run_at=to_response_tz(at, zone),
            origin_time=to_response_tz(rows[0].origin_time, zone),
            forecast_context=rows[0].forecast_context,
            points=[
                ForecastPoint(
                    timestamp=to_response_tz(r.forecast_time, zone),
                    occupancy=r.presence,
                    energy_kWh=r.energy_kwh,
                    energy_quantiles={
                        k.removeprefix("energy_q"): v
                        for k, v in (r.quantiles_json or {}).items()
                        if k.startswith("energy_q")
                    }
                    or None,
                    quantiles={
                        k.removeprefix("presence_q"): v
                        for k, v in (r.quantiles_json or {}).items()
                        if k.startswith("presence_q")
                    }
                    or None,
                )
                for r in rows
            ],
        )


def _respond(response, result):
    response.headers["Cache-Control"] = "no-store"
    if isinstance(result, Pending):
        response.status_code = 202
        response.headers["Retry-After"] = "2"
    return result


@router.post(
    "/pilot/{pilot_id}/forecast",
    response_model=Issued | Pending,
    responses={202: {"model": Pending}},
)
async def issue_forecast(
    pilot_id: UUID,
    response: Response,
    user: Annotated[TokenData, Depends(get_current_user)],
    options: IssueOptions | None = None,
):
    """Generate with the current job. Poll the returned request_id on HTTP 202."""
    deadline = monotonic() + (options or IssueOptions()).wait_seconds
    request_id = await run_in_threadpool(_request, pilot_id, user, options)
    delay = 0.15
    while True:
        result = await run_in_threadpool(_read, pilot_id, request_id, user)
        if isinstance(result, Issued) or monotonic() >= deadline:
            return _respond(response, result)
        await asyncio.sleep(min(delay, max(0, deadline - monotonic())))
        delay = min(delay * 1.6, 1.0)


@router.get(
    "/pilot/{pilot_id}/forecast/{request_id}",
    response_model=Issued | Pending,
    responses={202: {"model": Pending}},
)
def read_forecast(
    pilot_id: UUID,
    request_id: UUID,
    response: Response,
    user: Annotated[TokenData, Depends(get_current_user)],
):
    """Read a particular on-demand run without starting another one."""
    return _respond(response, _read(pilot_id, request_id, user))
