BEGIN;
ALTER TABLE public.forecast_jobs ADD COLUMN IF NOT EXISTS active_version_id uuid;
ALTER TABLE public.forecast_jobs ADD COLUMN IF NOT EXISTS legacy_config json;
ALTER TABLE public.forecast_jobs ADD COLUMN IF NOT EXISTS last_result json;
CREATE TABLE IF NOT EXISTS public.forecast_operations (
    id uuid PRIMARY KEY,
    id_pilot uuid NOT NULL REFERENCES public.pilot(id) ON DELETE CASCADE,
    kind varchar NOT NULL,
    status varchar NOT NULL,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    config json NOT NULL,
    summary json NOT NULL,
    data bytea
);
CREATE INDEX IF NOT EXISTS ix_forecast_operations_id_pilot ON public.forecast_operations(id_pilot);
COMMIT;
