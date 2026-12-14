from dataclasses import replace
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from uuid import UUID, uuid4

import numpy as np
import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app.api.routes import forecaster as endpoints
from app.models import Base, Chargers, ChargingSessions, ForecastJobDB, Owners, Pilot
from app.services.common.auth import get_current_user, TokenData
from app.services.ev_forecast import celery_pipeline as pipeline
from app.services.ev_forecast.forecast_manifest import ForecastJob
from app.services.ev_forecast.input_modes import age_counts, frozen_profile, validate_options, effective_mode
from app.services.ev_forecast.site_calendar import SiteCalendar


def test_duration_bands_censor_ends_and_target_slot_uses_only_past():
    now=pd.Timestamp("2026-10-25T10:00:00Z")
    starts=[now-pd.Timedelta(hours=x) for x in (0,1,4,7,2)]
    counts=age_counts(starts,[None,None,None,now,now-pd.Timedelta(hours=1)],pd.DatetimeIndex([now]))
    assert [int(v[0]) for v in counts.values()]==[1,1,1]
    ix=pd.date_range(now-pd.Timedelta(weeks=3),now+pd.Timedelta(weeks=2),freq="15min")
    sig=pd.Series(np.where(ix<=now,2,99),index=ix)
    val=frozen_profile(pd.DatetimeIndex([now]),pd.DatetimeIndex([now+pd.Timedelta(weeks=1)]),sig)
    assert val[0]==2


def test_mode_validation_and_unknown_vs_zero():
    t=pd.Timestamp("2026-11-04T13:00Z")
    config=dict(snapshot_id=uuid4(),on_stale="calendar_only",max_live_age_minutes=15,fallback_kind="reg_prob")
    o=validate_options("timestral",config,"Europe/Brussels")
    assert effective_mode("timestral",o,t)==("reg_prob","calendar_only","stale_live_feed")
    assert effective_mode("timestral",o.model_copy(update={"live_valid_at":t}),t)==("timestral","live","scheduled")
    for kind,options in [("timestral",{"input_mode":"calendar_only","snapshot_id":uuid4()}),
                         ("reg",{"input_mode":"calendar_only"}),("reg",{"made_up":1})]:
        with pytest.raises(ValueError):
            validate_options(kind,options,"UTC")
    with pytest.raises(ValueError):
        validate_options("timestral",{},"UTC","1h")
    assert effective_mode("reg",validate_options("reg",{"max_live_age_minutes":10},"UTC"),t)[1] is None


@pytest.fixture
def isolated_db():
    # Never connect to the application's DATABASE_URL. This test owns a private
    # temporary PostgreSQL server with a Unix socket and no TCP listener.
    if os.geteuid()==0 or not all(shutil.which(k) for k in ("initdb","pg_ctl")):
        pytest.skip("Local PostgreSQL tools and an unprivileged account required")
    with tempfile.TemporaryDirectory(prefix="evpg-",dir="/tmp") as directory:
        data=Path(directory)/"pg"
        subprocess.run(["initdb","-A","trust","-U","postgres","--no-locale","-D",str(data)],check=True,stdout=subprocess.DEVNULL)
        subprocess.run(["pg_ctl","-D",str(data),"-l",str(Path(directory)/"postgres.log"),"-o",
                        f"-k {directory} -p 55439 -c listen_addresses=''","-w","start"],check=True,stdout=subprocess.DEVNULL)
        eng=create_engine("postgresql+psycopg2://postgres@/postgres",connect_args={"host":directory,"port":55439})
        try:
            Base.metadata.create_all(eng)
            migration=Path("app/db/migrations/add_forecast_inputs.sql").read_text()
            with eng.connect().execution_options(isolation_level="AUTOCOMMIT") as db:
                db.exec_driver_sql(migration)
                db.exec_driver_sql(migration)
            yield sessionmaker(bind=eng),eng
        finally:
            eng.dispose()
            subprocess.run(["pg_ctl","-D",str(data),"-m","immediate","-w","stop"],check=True,stdout=subprocess.DEVNULL)


def test_export_worker_and_http_results(isolated_db,monkeypatch,tmp_path):
    factory,engine=isolated_db
    monkeypatch.setattr(endpoints,"SessionLocal",factory)
    monkeypatch.setattr(pipeline,"forecast_artifacts_dir",lambda:tmp_path)
    owner,pilot,charger,other=uuid4(),uuid4(),uuid4(),uuid4()
    app=FastAPI();app.include_router(endpoints.router)
    app.dependency_overrides[get_current_user]=lambda:TokenData(owner,"test","admin")
    client=TestClient(app);base=f"/forecaster/pilot/{pilot}"
    now=datetime.now(timezone.utc)
    with factory() as db:
        db.add(Owners(id=owner,user="test",password="unused",company_name="test"))
        db.flush()
        db.add_all([Pilot(id=pid,name=str(pid),id_owner=owner,timezone_name="Europe/Brussels") for pid in (pilot,other)])
        db.flush()
        db.add(Chargers(id=charger,id_pilot=pilot,name="test",type="AC",latitude=0,longitude=0,nominal_power=11,plugs="2"))
        db.add(ForecastJobDB(id=uuid4(),job_id="test",id_pilot=pilot,kind="reg_prob",freq="15min",horizon=4,timezone="Europe/Brussels",artifact_path="m.pkl"))
        db.flush()
        def row(start):
            return ChargingSessions(id=uuid4(),id_charger=charger,start_time=start,end_time=start+timedelta(hours=2),energy_delivered_kwh=7,
                                    forecasted_energy_kwh=0,forecasted_energy_kwh_std=0,forecasted_duration_hours=0,forecasted_duration_hours_std=0)
        for h in range(0,24*35,6):db.add(row(now-timedelta(days=36)+timedelta(hours=h)))
        db.commit()
        exported=client.post(base+"/snapshots",json={"data_through":now.isoformat()})
        assert exported.status_code==201,exported.text
        snapshot=exported.json()["snapshot_id"]
        opts={"input_mode":"calendar_only","snapshot_id":snapshot,"calendar":{"country":"BE","version":"test"},
              "statistics_resolution_minutes":60}
        assert client.patch(base+"/forecast_job",json={"options":{**opts,"statistics_resolution_minutes":45}}).status_code == 422
        cfg=client.patch(base+"/forecast_job",json={"options":opts})
        assert cfg.status_code==200 and cfg.json()["options"]==opts
        assert client.patch(base+"/forecast_job",json={"kind":"timestral"}).status_code==422
        from app.services.ev_forecast.api_configuration import check_job
        from fastapi import HTTPException
        with pytest.raises(HTTPException) as e:check_job(db,other,"reg",opts,"UTC","15min",4)
        assert e.value.status_code==422
        job=ForecastJob("test",pilot,True,15,"m.pkl","reg_prob",freq="15min",horizon=4,timezone="Europe/Brussels",options=opts)
        seen=[]
        event.listen(engine,"before_cursor_execute",lambda conn,cur,s,*args:seen.append(s))
        issue=now+timedelta(minutes=5)
        assert pipeline.run_forecast_job(db,job,issue_time=issue)["rows"]==4
        assert all("FROM charging_sessions" not in q for q in seen)
        url=base+"/total_occupancy"
        before=client.get(url).json()
        assert len(before)==4 and all(len(r["quantiles"])==11 and max(r["quantiles"].values())<=2 for r in before)
        assert before[0]["forecast_context"]["snapshot_id"]==snapshot and before[0]["forecast_context"]["input_mode"]=="calendar_only"
        assert before[0]["forecast_context"]["statistics_resolution_minutes"] == 60
        db.add(row(now-timedelta(days=8)));db.add(row(now-timedelta(minutes=2)));db.commit()
        next(tmp_path.glob("*.pkl")).unlink()  # Rebuild from the pinned export after backfill.
        assert pipeline.run_forecast_job(db,job,issue_time=issue+timedelta(microseconds=1))["artifact_trained"]
        assert client.get(url).json()==before
        fresh=replace(job,options={"max_live_age_minutes":5,"on_stale":"calendar_only","snapshot_id":snapshot})
        assert pipeline.run_forecast_job(db,fresh,issue_time=issue+timedelta(seconds=1))["rows"]==4
        assert client.get(url).json()[0]["forecast_context"]["reason"]=="stale_live_feed"
        assert pipeline.run_forecast_job(db,replace(job,options={"max_live_age_minutes":10}),issue_time=issue)["rows"]==0
        assert client.post(base+"/forecast_feed",json={"valid_at":now.isoformat()}).status_code==200
        assert client.post(base+"/forecast_feed",json={"valid_at":(now-timedelta(hours=1)).isoformat()}).status_code==422
        # Exercise the full worker -> SQL -> HTTP path. Native checkpoint
        # inference is separately exercised with the downloaded weights on Elettra.
        from app.services.ev_forecast import timestral_adapter as adapter
        ts_job=replace(job,kind="timestral",horizon=96,options={"history_weeks":2,"calendar":{"country":"BE"}})
        assert pipeline.run_forecast_job(db,replace(ts_job,options={"history_weeks":12}),issue_time=issue)["reason"]=="insufficient_timestral_history"
        monkeypatch.setattr(adapter,"get_timestral_weights_dir",lambda size:tmp_path)
        def infer(series, future, *, weights_dir, calendar_features, capacity, current_occupancy):
            assert capacity==2 and current_occupancy==1 and len(series)==2*7*96
            assert list(calendar_features)==["hour","weekday","weekend","public_holiday","dst"]
            assert len(future)==96 and future[0]==series.index[-1]+pd.Timedelta(minutes=15)
            return pd.DataFrame({"time":future, "presence":np.ones(96), **{
                f"presence_q{q}":np.full(96, q*capacity) for q in adapter._QUANTILES}})
        monkeypatch.setattr(adapter,"forecast_timestral",infer)
        assert pipeline.run_forecast_job(db,ts_job,issue_time=issue+timedelta(seconds=2))["rows"]==96
        ts_rows=client.get(url).json()
        assert len(ts_rows)==96 and all(len(r["quantiles"])==21 and r["forecast_context"]["model"]=="timestral" for r in ts_rows)
        assert all(r["energy_kWh"] is None for r in client.get(base+"/total_energy").json())
        stale_ts=replace(ts_job,options={"snapshot_id":snapshot,"on_stale":"calendar_only",
                                         "max_live_age_minutes":5,"fallback_kind":"sim"})
        sim_issue=issue+timedelta(seconds=3)
        assert pipeline.run_forecast_job(db,stale_ts,issue_time=sim_issue)["rows"]==96
        sims=client.get(url).json()
        assert sims[0]["forecast_context"]["model"]=="sim" and sims[0]["forecast_context"]["requested_model"]=="timestral"
        origin=pd.Timestamp(sims[0]["origin_time"])
        assert [pd.Timestamp(r["timestamp"])-origin for r in sims]==[pd.Timedelta(minutes=15*i) for i in range(1,97)]
        next(tmp_path.glob("*.sim.calendar.*.pkl")).unlink()
        assert pipeline.run_forecast_job(db,stale_ts,issue_time=sim_issue+timedelta(microseconds=1))["artifact_trained"]
        assert sims==client.get(url).json()
        # A regression taking over from a simulator follows the latter's grid.
        as_reg=replace(job,kind="sim",sim_dt_hours=.5,sim_steps=3,
                       options={"snapshot_id":snapshot,"on_stale":"calendar_only",
                                "max_live_age_minutes":5,"fallback_kind":"reg"})
        assert pipeline.run_forecast_job(db,as_reg,issue_time=issue+timedelta(seconds=4))["rows"]==3
        switched=client.get(url).json()
        assert all(r["forecast_context"]["model"]=="reg" for r in switched)
        assert pd.Timestamp(switched[-1]["timestamp"])-pd.Timestamp(switched[0]["origin_time"])==pd.Timedelta(minutes=90)
        app.dependency_overrides[get_current_user]=lambda:TokenData(uuid4(),"unrelated","user")
        assert client.post(base+"/snapshots",json={}).status_code==403
