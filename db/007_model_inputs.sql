BEGIN;
ALTER TABLE models DROP CONSTRAINT IF EXISTS models_hardware_tier_check;
ALTER TABLE models ADD CONSTRAINT models_hardware_tier_check
    CHECK (hardware_tier IN ('gpu.small', 'gpu.t4', 'cpu.remote', 'cpu.local'));
ALTER TABLE model_versions ADD COLUMN IF NOT EXISTS input_schema jsonb;
COMMIT;
