ALTER TABLE model_versions ADD COLUMN IF NOT EXISTS purge_requested_at timestamptz;
