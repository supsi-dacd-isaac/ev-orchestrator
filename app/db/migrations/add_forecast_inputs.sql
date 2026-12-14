-- Transaction managed by app.db.migrate. Keep this revision immutable.
ALTER TABLE public.forecast_jobs ADD COLUMN IF NOT EXISTS options json;
ALTER TABLE public.ev_pilot_forecast_timeseries ADD COLUMN IF NOT EXISTS forecast_context json;
ALTER TABLE public.ev_pilot_forecast_timeseries ALTER COLUMN energy_kwh DROP NOT NULL;
CREATE TABLE IF NOT EXISTS public.forecast_history_snapshots (
    id uuid PRIMARY KEY,
    id_pilot uuid NOT NULL REFERENCES public.pilot(id) ON DELETE CASCADE,
    created_at timestamptz NOT NULL,
    data_through timestamptz NOT NULL,
    sessions integer NOT NULL,
    payload bytea NOT NULL
);
