"""Offline replay. Read station,t0,t1,hours,kwh CSV on stdin; write aggregate metrics and predictions."""
import argparse
from pathlib import Path
import json
import sys

import numpy as np
import pandas as pd

from app.services.ev_forecast.ev_total_forecaster import ForecasterReg, ForecasterRegProb, ForecasterSim
from app.services.ev_forecast.site_calendar import SiteCalendar
from app.services.ev_forecast.intervals import interval_values


def evaluate():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--timezone", required=True)
    ap.add_argument("--country", required=True)
    ap.add_argument("--capacity", type=int, required=True)
    ap.add_argument("--stride-hours", type=int, default=9)
    ap.add_argument("--statistics-resolution-minutes", type=int, choices=(15, 30, 60, 120), default=15)
    ap.add_argument("--output", required=True, type=Path)
    ap.add_argument("--part", choices=["reg", "sim", "baseline"], required=True)
    args = ap.parse_args()
    tz=args.timezone
    site=SiteCalendar({"country":args.country}, tz)
    raw=pd.read_csv(sys.stdin)
    d=pd.DataFrame({"start_time":pd.to_datetime(raw.t0,unit="s",utc=True),
                    "end_time_connection":pd.to_datetime(raw.t1,unit="s",utc=True),
                    "station_id":raw.station.astype(str),"duration_connection":raw.hours,
                    "energy (kWh)":raw.kwh})
    start=pd.Timestamp(args.start,tz=tz)
    end=pd.Timestamp(args.end,tz=tz)
    train=d[d.end_time_connection<=start].copy()
    issues=pd.date_range(start,end-pd.Timedelta(days=1),freq=f"{args.stride_hours}h")
    dt=pd.Timedelta(minutes=15)
    def truth_at(grid):
        return d.start_time.sort_values().searchsorted(grid,side="right")-d.end_time_connection.sort_values().searchsorted(grid,side="right")
    targets=pd.DatetimeIndex(np.repeat(issues,96))+np.tile(np.arange(1,97),len(issues))*dt
    truth=interval_values(d.start_time,d.end_time_connection,targets,dt).reshape(-1,96); t0=truth_at(issues)
    assert not train.empty and truth.max()<=args.capacity
    args.output.mkdir(parents=True,exist_ok=True)
    result={}
    common=np.ones(truth.shape,dtype=bool)
    weekend=(targets.dayofweek>=5).reshape(-1,96)
    masks={"common":common,"morning":common&(~weekend)&((targets.hour>=7)&(targets.hour<10)).reshape(-1,96),
           "weekend":common&weekend,"holiday":common&site.features(targets).public_holiday.to_numpy(bool).reshape(-1,96),
           "dst_transition":common & np.asarray([x.utcoffset()!=(x-pd.Timedelta(hours=24)).utcoffset() for x in targets]).reshape(-1,96)}
    def record(name,point,q=None):
        point=np.clip(point,0,args.capacity)
        assert point.shape==truth.shape
        out={}
        for key,mask in masks.items():
            if not mask.any():out[key]={"n":0};continue
            err=(point-truth)[mask]
            rec={"n":int(mask.sum()),"mae":float(abs(err).mean()),"rmse":float(np.sqrt((err**2).mean()))}
            if q is not None:
                lo,hi=q[:,:,0][mask],q[:,:,-1][mask]; obs=truth[mask]; levels=np.arange(1,10)/10
                res=obs[:,None]-q[mask]
                rec.update(coverage=float(((lo<=obs)&(obs<=hi)).mean()),width=float((hi-lo).mean()),
                           pinball=float(np.maximum(levels*res,(levels-1)*res).mean()))
            out[key]=rec
        result[name]=out
        data=dict(origin_epoch=issues.as_unit("s").asi8,truth=truth,point=point)
        if q is not None:data["q"]=q
        np.savez_compressed(args.output/(name+".npz"),**data)
        print(name,len(issues),out["common"],flush=True)
        (args.output/(args.part+".json")).write_text(json.dumps(result,indent=1))
    if args.part in ("baseline","reg"):
        for mode in (["legacy","slot"] if args.part=="baseline" else ["calendar_only","live"]):
            if mode=="slot":
                x=ForecasterReg(train,freq="15min",horizon=96,timezone=tz)._signals(train,None).presence
                med=x.groupby([x.index.dayofweek,x.index.hour,x.index.minute]).median()
                p=med.reindex(list(zip(targets.dayofweek,targets.hour,targets.minute))).fillna(x.median()).to_numpy().reshape(-1,96)
                record("historical_slot_median",p);continue
            legacy=mode=="legacy"; clock=mode=="calendar_only"
            cls=ForecasterReg if legacy else ForecasterRegProb
            params=dict(freq="15min",horizon=96,timezone=tz,lgb_params={"n_jobs":3},
                        statistics_resolution_minutes=args.statistics_resolution_minutes if not legacy else 15,
                        input_mode="calendar_only" if clock else "live",calendar=None if legacy else site,use_connection_ages=not (legacy or clock))
            model=cls(train,**params).train()
            if clock:
                X=pd.DataFrame({"hour":issues.hour+issues.minute/60,"dayofweek":issues.dayofweek,"month":issues.month},index=issues)
                history=model.frozen_history
            else:
                X,_,_,history=model.format(d,inference=True,with_history=True)
                X=X.loc[issues]
                np.testing.assert_array_equal(X.presence_now,t0)
            pred=model.predict(X,history=history) if legacy else model.predict_pdf(X,history=history)
            p=pred.presence.to_numpy().reshape(-1,96)
            if legacy:record("reg_legacy",p)
            else:
                q=np.clip(np.stack([pred[f"presence_q{q}"].to_numpy().reshape(-1,96) for q in model.quantiles[1:-1]],axis=-1),0,args.capacity)
                record("reg_prob_"+mode,p,q)
    else:
        for mode in ("calendar_only","live"):
            model=ForecasterSim(train,rng=np.random.default_rng(421),timezone=tz,calendar=site,
                                statistics_resolution_minutes=args.statistics_resolution_minutes)
            rows=[]
            for t in issues:
                kw={}
                if mode=="live":
                    active=d[(d.start_time<=t)&(d.end_time_connection>t)]
                    ages={s:((t-ss.start_time).dt.total_seconds()/3600).tolist() for s,ss in active.groupby("station_id")}
                    kw=dict(observed_ages=ages,observed_counts={s:len(v) for s,v in ages.items()})
                pred=model.predict(start_time=t,steps=96,dt_hours=.25,power_kw=11,input_mode=mode,calendar=site,**kw)
                rows.append(pred.connected_evs.to_numpy())
            record("sim_"+mode,np.stack(rows))


if __name__=="__main__":
    evaluate()
