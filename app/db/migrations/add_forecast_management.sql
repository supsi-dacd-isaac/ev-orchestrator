-- Transaction managed by app.db.migrate. Keep this revision immutable.
ALTER TABLE public.forecast_jobs ADD COLUMN IF NOT EXISTS active_version_id uuid;
ALTER TABLE public.forecast_jobs ADD COLUMN IF NOT EXISTS legacy_config json;
ALTER TABLE public.forecast_jobs ADD COLUMN IF NOT EXISTS last_result json;
ALTER TABLE public.forecast_jobs ADD COLUMN IF NOT EXISTS next_retrain_at timestamptz;
-- Preserve timers which were running under the earlier forecast-enabled rule.
UPDATE public.forecast_jobs
SET next_retrain_at = now() + make_interval(days => (options->>'retrain_days')::int)
WHERE active_version_id IS NOT NULL AND enabled AND next_retrain_at IS NULL
  AND kind IN ('sim', 'reg', 'reg_prob')
  AND CASE WHEN options->>'retrain_days' ~ '^[1-9][0-9]{0,2}$'
           THEN (options->>'retrain_days')::int BETWEEN 1 AND 365 ELSE false END;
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
